"""BearTracks Sniper: watches a course in Schedule Builder and enrolls you when a seat opens.

Start it with run.bat (Windows) or run.sh (macOS/Linux). Every setting lives in .env next to
this file; the first run creates it from .env.example and asks for anything required.
"""
import getpass
import json
import os
import re
import shutil
import time
from pathlib import Path

import requests
from dotenv import load_dotenv, set_key, unset_key
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import expect
from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
ENV_TEMPLATE_PATH = BASE_DIR / ".env.example"
# Kept between runs so the browser stays signed in and MFA isn't needed every time
PROFILE_DIR = BASE_DIR / "browser-profile"

# User settings belong in .env. These describe the BearTracks site itself and only
# need changing if the university changes its pages.
PORTAL_URL = "https://www.beartracks.ualberta.ca/"
SSO_BUTTON = "img[alt='Click for single sign-on']"
SCHEDULE_BUILDER_LINK = "text=My Schedule Builder"
TERM_LINKS = "a[href^='javascript:UU.caseTermContinue(']"
# "Full classes" switch: must be on, or a full course shows no schedule results and no seat count
REQUIRED_SWITCH = "#hide_full_label"
# Extra wait after the enrollment result loads, before the screenshot for Discord
SCREENSHOT_SETTLE_SECONDS = 3

QUESTIONS = [
    ("UOFA_USERNAME", "Your CCID (the part before @ualberta.ca)", {}),
    ("UOFA_PASSWORD", "Your CCID password (hidden as you type)", {"secret": True}),
    ("COURSES", "Courses to watch, as shown in Schedule Builder, separated by commas (e.g. INT D 249, CMPUT 301). "
                "To watch only certain sections, add their class numbers after a colon (e.g. BUEC 342: 12345)", {}),
    ("DISCORD_WEBHOOK_URL", "Discord webhook URL for alerts (optional, press Enter to skip)", {"required": False}),
    ("DISCORD_USER_ID", "Your Discord user ID so alerts ping you (optional, press Enter to skip)", {"required": False}),
]


def ask(prompt, secret=False, required=True):
    read = getpass.getpass if secret else input
    while True:
        value = read(f"{prompt}: ").strip()
        if value or not required:
            return value
        print("  This one is required.")


def should_ask(key, required, first_run):
    value = os.getenv(key)
    if value:
        return False
    if required:
        return True
    # Optional settings are offered on the first run, or if the key is missing from an older .env.
    # After that an empty value means "off", so we don't nag every time.
    if key == "DISCORD_USER_ID" and not os.getenv("DISCORD_WEBHOOK_URL"):
        return False
    return first_run or value is None


def int_setting(key, default):
    value = os.getenv(key) or str(default)
    if not value.isdigit():
        raise SystemExit(f"{key} in .env must be a whole number, but it's '{value}'.")
    return int(value)


def load_config():
    """Create .env from the template if needed, ask for anything missing, then return all settings."""
    first_run = not ENV_PATH.exists()
    if first_run:
        shutil.copy(ENV_TEMPLATE_PATH, ENV_PATH)
        print("First-time setup. Answers are saved to .env in this folder, along with every other setting.\n")
    load_dotenv(ENV_PATH)

    # Older .env files had a single COURSE_IDENTIFIER; move it over so nobody has to retype it
    if not os.getenv("COURSES") and os.getenv("COURSE_IDENTIFIER"):
        os.environ["COURSES"] = os.environ["COURSE_IDENTIFIER"]
        set_key(ENV_PATH, "COURSES", os.environ["COURSES"])
        unset_key(ENV_PATH, "COURSE_IDENTIFIER")

    for key, prompt, options in QUESTIONS:
        if should_ask(key, options.get("required", True), first_run):
            value = ask(prompt, **options)
            set_key(ENV_PATH, key, value)
            os.environ[key] = value

    # Each entry is "INT D 249" (watch every section shown) or "BUEC 342: 12345 12346" (only those class numbers)
    sections = {}
    for entry in os.environ["COURSES"].split(","):
        name, _, numbers = entry.partition(":")
        if not name.strip():
            continue
        class_numbers = numbers.split()
        if not all(number.isdigit() for number in class_numbers):
            raise SystemExit(f"'{entry.strip()}' in COURSES: class numbers after the colon must be numbers, e.g. BUEC 342: 12345")
        sections[" ".join(name.split())] = class_numbers
    if not sections:
        raise SystemExit("COURSES in .env is empty. Add at least one course, e.g. COURSES='INT D 249'.")

    return {
        "username": os.environ["UOFA_USERNAME"],
        "password": os.environ["UOFA_PASSWORD"],
        "courses": list(sections),
        "sections": sections,
        "webhook": os.getenv("DISCORD_WEBHOOK_URL", ""),
        "discord_user_id": os.getenv("DISCORD_USER_ID", ""),
        "check_interval": int_setting("CHECK_INTERVAL_SECONDS", 30),
        "login_failure_threshold": int_setting("LOGIN_FAILURE_NOTIFY_THRESHOLD", 3),
    }


def notify(config, message, screenshot=None):
    """Print the message and send it to Discord, with a PNG screenshot (bytes) attached if given."""
    print(message)
    if not config["webhook"]:
        return
    if config["discord_user_id"]:
        message = f"<@{config['discord_user_id']}> {message}"
    try:
        if screenshot:
            # Discord takes attachments only as multipart form data, with the text in a payload_json field
            requests.post(
                config["webhook"],
                data={"payload_json": json.dumps({"content": message})},
                files={"file": ("enrollment.png", screenshot, "image/png")},
                timeout=30,
            ).raise_for_status()
        else:
            requests.post(config["webhook"], json={"content": message}, timeout=10)
    except Exception as e:
        print(f"Failed to send Discord notification: {e}")


def select_term(page):
    """Click the saved term, or list the available terms and let the user pick one the first time."""
    links = page.locator(TERM_LINKS)
    links.first.wait_for()

    term_id = os.getenv("TERM_ID")
    if not term_id:
        terms = []
        for i in range(links.count()):
            link = links.nth(i)
            match = re.search(r"caseTermContinue\((\d+)\)", link.get_attribute("href") or "")
            if match:
                terms.append((match.group(1), link.inner_text().strip() or f"Term {match.group(1)}"))

        print("\nWhich term is the course in?")
        for number, (_, name) in enumerate(terms, start=1):
            print(f"  {number}. {name}")
        term_id = None
        while term_id is None:
            choice = input("Type the number or the term name: ").strip()
            if choice.isdigit() and 1 <= int(choice) <= len(terms):
                term_id = terms[int(choice) - 1][0]
                continue
            # Accept "Fall 2026" or just "fall", as long as it matches exactly one term
            matches = [tid for tid, name in terms if choice and choice.lower() in name.lower()]
            if len(matches) == 1:
                term_id = matches[0]
            else:
                print(f"  Didn't match one term. Type a number from 1 to {len(terms)}.")
        set_key(ENV_PATH, "TERM_ID", term_id)
        os.environ["TERM_ID"] = term_id

    term_link = page.locator(f"a[href='javascript:UU.caseTermContinue({term_id});']")
    if term_link.count() == 0:
        raise RuntimeError(f"Term {term_id} isn't listed anymore. Delete the TERM_ID line in .env to pick again.")
    term_link.first.click()
    page.wait_for_load_state("networkidle")


def open_schedule_builder(page, config):
    """Log in through the portal, open My Schedule Builder and select the term.
    Schedule Builder opens as a popup, so this returns that new tab — the caller must use it from then on."""
    page.goto(PORTAL_URL)
    sso_button = page.locator(SSO_BUTTON)
    schedule_builder_link = page.locator(SCHEDULE_BUILDER_LINK)

    # The saved browser profile may still be signed in, in which case the login steps are skipped
    sso_button.or_(schedule_builder_link).first.wait_for()
    if sso_button.count() > 0:
        sso_button.click()
        username_field = page.locator("#username")
        username_field.or_(schedule_builder_link).first.wait_for()
        if username_field.count() > 0:
            username_field.fill(config["username"])
            page.locator("#user_pass").fill(config["password"])
            page.keyboard.press("Enter")
            print("Logging in... if you're asked for MFA, approve it in the browser window.")

    schedule_builder_link.wait_for()
    with page.expect_popup() as popup_info:
        schedule_builder_link.click()
    schedule_builder_page = popup_info.value
    schedule_builder_page.wait_for_load_state("domcontentloaded")

    select_term(schedule_builder_page)
    return schedule_builder_page


def ensure_switch_on(page):
    """Turn the Schedule Builder switch on if it's off.
    Clicking blindly would flip it back off whenever a reload keeps it on, so check the
    checkbox behind it first."""
    switch = page.locator(REQUIRED_SWITCH).first
    try:
        switch.wait_for(timeout=60_000)
    except PlaywrightTimeout:
        raise RuntimeError(f"Couldn't find the switch ({REQUIRED_SWITCH}) in Schedule Builder.")
    checkbox = switch.locator("input.mdl-switch__input")
    if checkbox.is_checked():
        return
    # Click the label, not .mdl-switch__thumb: MDL lays its ripple span over the thumb, so Playwright
    # sees the thumb as covered and keeps scrolling and retrying forever. The ripple is inside the
    # label, so a click on the label goes through, and the label toggles its checkbox.
    switch.click(timeout=30_000)
    expect(checkbox).to_be_checked()
    page.wait_for_load_state("networkidle")


def find_seat_spans(page, course):
    """Every seat count under the course's heading in the schedule results: one per section
    (a lecture and a lab each have their own), stopping at the next course's heading."""
    title = f"h4[@class='course_title'][contains(@aria-label, '{course}')]"
    seat_spans = page.locator(
        f"xpath=//span[@class='seatText'][preceding::h4[@class='course_title'][1][self::{title}]]"
    )
    try:
        seat_spans.first.wait_for(timeout=60_000)
    except PlaywrightTimeout:
        print(
            f"Still can't find {course} on the page. Make sure it's added to your courses in "
            f"Schedule Builder and the name matches exactly. Waiting..."
        )
        seat_spans.first.wait_for()
    return seat_spans


# For each seat count, climb to the biggest element holding only that one count: the section's
# block, whose text includes its class number (e.g. 80672). Done in the page because the
# block's markup isn't something we can name with a stable selector.
SECTION_TEXT_JS = """spans => spans.map(span => {
    let block = span;
    while (block.parentElement && block.parentElement.querySelectorAll('span.seatText').length === 1) {
        block = block.parentElement;
    }
    return {seats: span.innerText.trim(), section: block.innerText};
})"""


def read_sections(spans, class_numbers):
    """Seat texts for the course's sections, limited to class_numbers if any were given.
    Returns (seat texts, class numbers that weren't found on the page)."""
    sections = spans.evaluate_all(SECTION_TEXT_JS)
    if not class_numbers:
        return [section["seats"] for section in sections], []
    picked, missing = [], []
    for number in class_numbers:
        # Compare whole numbers, so 8067 doesn't match a section whose class number is 80672
        matches = [s["seats"] for s in sections if number in re.findall(r"\d+", s["section"])]
        if matches:
            picked.append(matches[0])
        else:
            missing.append(number)
    return picked, missing


def parse_seats(seat_text):
    """'Seats: 70/98' -> (70, 98): seats taken, then capacity. Returns None if it doesn't parse."""
    match = re.search(r"(\d+)\s*/\s*(\d+)", seat_text)
    return (int(match.group(1)), int(match.group(2))) if match else None


def reopen_schedule_builder(stale_page, config):
    """Go through login and Schedule Builder again from whatever page we're stuck on, then close that page."""
    schedule_builder_page = open_schedule_builder(stale_page, config)
    stale_page.close()
    return schedule_builder_page


def enroll(page):
    page.locator("text=Get this Schedule").click()

    do_actions_button = page.locator("input[value='Do Actions']")
    do_actions_button.wait_for()
    do_actions_button.scroll_into_view_if_needed()
    do_actions_button.click()

    confirm_button = page.locator("input.big_button.pbut1")
    confirm_button.wait_for()
    confirm_button.click()


def take_screenshot(page):
    """Full-page PNG of whatever the tab shows now (the enrollment result), or None if it fails.
    A failed screenshot must never stop the bot, so errors are only printed."""
    started = time.monotonic()
    try:
        # Right after the confirm click the old page is still showing, so first wait for the
        # confirm button to go away, which means the result page has replaced it.
        try:
            page.locator("input.big_button.pbut1").wait_for(state="detached", timeout=15_000)
        except PlaywrightTimeout:
            print("  Screenshot: the confirm button was still there after 15s, going ahead anyway.")
        # "load", not "networkidle": BearTracks pages can keep making requests in the background,
        # so the network may never go quiet and "networkidle" would sit out its whole timeout.
        try:
            page.wait_for_load_state("load", timeout=15_000)
        except PlaywrightTimeout:
            print("  Screenshot: the result page hadn't finished loading after 15s, going ahead anyway.")
        # The result table can still be drawing after the page loads
        time.sleep(SCREENSHOT_SETTLE_SECONDS)
        screenshot = page.screenshot(full_page=True, timeout=30_000)
        print(f"  Screenshot taken {time.monotonic() - started:.0f}s after confirming.")
        return screenshot
    except Exception as e:
        print(f"Couldn't take a screenshot: {e}")
        return None


def launch_browser(p):
    options = {
        "user_data_dir": str(PROFILE_DIR),
        "headless": False,
        "args": ["--start-maximized"],
        # Without this Playwright pins the page to 1280x720 even when the window is maximized
        "no_viewport": True,
    }
    try:
        return p.chromium.launch_persistent_context(channel="chrome", **options)
    except PlaywrightError:
        print("Google Chrome not found, using Playwright's built-in Chromium instead.")
        return p.chromium.launch_persistent_context(**options)


def watch_and_enroll(config):
    remaining = list(config["courses"])
    with sync_playwright() as p:
        context = launch_browser(p)
        # BearTracks can be very slow, so never give up waiting on a page
        context.set_default_timeout(0)

        page = context.pages[0] if context.pages else context.new_page()
        seat_spans = {}
        consecutive_login_failures = 0
        # Set whenever we're not sure the tab is still on Schedule Builder: at startup, after the
        # session expires, after enrolling, and after unexpected errors
        needs_reopen = True
        started = False

        while remaining:
            if needs_reopen:
                try:
                    page = reopen_schedule_builder(page, config)
                    ensure_switch_on(page)
                    seat_spans = {course: find_seat_spans(page, course) for course in remaining}
                    needs_reopen = False
                    consecutive_login_failures = 0
                except Exception as relogin_error:
                    consecutive_login_failures += 1
                    print(f"Getting back to Schedule Builder failed (attempt {consecutive_login_failures}): {relogin_error}")
                    if consecutive_login_failures == config["login_failure_threshold"]:
                        notify(
                            config,
                            f"Login has failed {consecutive_login_failures} times in a row — something may be "
                            f"wrong (site changed, bad credentials, etc). Still retrying automatically, "
                            f"but you may want to check.",
                        )
                    time.sleep(config["check_interval"])
                    continue

                if not started:
                    notify(config, f"BearTracks Sniper started — watching {', '.join(remaining)} for an opening.")
                    started = True

            try:
                page.reload(wait_until="networkidle")

                # Check if we got bounced to a login page instead of Schedule Builder
                if page.locator("#username").count() > 0:
                    notify(config, "Session expired — logging back in automatically.")
                    needs_reopen = True
                    continue

                ensure_switch_on(page)

                for course in list(remaining):
                    spans = seat_spans[course]
                    spans.first.wait_for(timeout=120_000)
                    spans.first.scroll_into_view_if_needed()

                    seat_texts, missing = read_sections(spans, config["sections"][course])
                    if missing:
                        print(
                            f"  Class number {', '.join(missing)} isn't in {course}'s schedule results. Pick that "
                            f"section in Schedule Builder so it's in the built schedule. Skipping {course} this round."
                        )
                        continue
                    print(f"{time.strftime('%H:%M:%S')}  {course}: {' | '.join(seat_texts)}")
                    seats = [parse_seats(text) for text in seat_texts]
                    if None in seats:
                        print(f"  Couldn't read a seat count for {course}, skipping it this round.")
                        continue

                    # Enroll only when every watched section (all of them shown, or just the chosen class numbers) has a free seat
                    if all(taken < capacity for taken, capacity in seats):
                        notify(config, f"Seat opened in {course} ({' | '.join(seat_texts)}) — enrolling now.")
                        enroll(page)
                        notify(
                            config,
                            f"Submitted enrollment for {course}. Screenshot of the result attached; "
                            f"check BearTracks to confirm it went through.",
                            screenshot=take_screenshot(page),
                        )
                        remaining.remove(course)
                        if remaining:
                            notify(config, f"Still watching {', '.join(remaining)}.")
                        # Enrolling leaves Schedule Builder, so the other courses' readings wait for the next round
                        needs_reopen = True
                        break

            except Exception as e:
                print(f"Error during check, will retry: {e}")
                needs_reopen = True

            time.sleep(config["check_interval"])

        notify(config, "Every watched course has been submitted for enrollment.")
        input("\nPress Enter to close the browser...")


def main():
    config = load_config()
    print(f"\nOpening a browser to watch {', '.join(config['courses'])}. Leave this window open; press Ctrl+C to stop.\n")
    try:
        watch_and_enroll(config)
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
