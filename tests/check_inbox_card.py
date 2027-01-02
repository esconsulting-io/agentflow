# /// script
# dependencies = ["playwright==1.66.0"]
# ///
"""Browser contract for the packaged decision card. Run with uv run tests/check_inbox_card.py.

Install Chromium once with uv run --no-project --with playwright==1.66.0 playwright install chromium.
"""

from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def check() -> None:
    url = (Path(__file__).parent / "fixtures/inbox_card_host.html").resolve().as_uri()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 320, "height": 780}, color_scheme="dark")
        page.clock.install()
        page.set_default_timeout(5000)
        page.goto(url)
        card = page.frame_locator("iframe")
        submit = card.get_by_role("button", name="Send answer")
        expect(card.get_by_text("Send the renewal quote to Dana?", exact=True)).to_be_visible()
        expect(submit).to_be_disabled()
        assert card.locator("body").evaluate("body => body.scrollWidth") == 320
        card.get_by_role("textbox", name="Your own answer").fill("hold")
        expect(card.get_by_text("Choose the matching option or reword your answer.")).to_be_visible()
        expect(submit).to_be_disabled()
        card.get_by_label("Hold for review").press("Space")
        page.evaluate("fail = true")
        submit.click()
        expect(card.get_by_text("Couldn’t update decisions. Try again.")).to_be_visible()
        expect(submit).to_be_focused()
        submit.click()
        expect(card.get_by_role("status")).to_contain_text("Answer sent")
        first_id = page.evaluate("first.id")
        assert page.evaluate("calls.filter(c => c.name === 'answer_decision').at(-1)") == {
            "name": "answer_decision",
            "arguments": {"id": first_id, "answers": {"choice": "hold"}},
            "_meta": {"inbox": {"key": "reply-" + first_id}},
        }

        card.get_by_label("Sales", exact=True).check()
        card.get_by_role("textbox", name="Your own answer").first.fill("Finance")
        card.get_by_role("textbox", name="Your own answer").last.fill("Quarterly results")
        page.evaluate("pending.pop()")
        page.clock.fast_forward(30000)
        expect(card.get_by_text("Review the <draft>?")).to_have_count(0)
        page.evaluate("pending.push(last)")
        expect(card.get_by_role("textbox", name="Your own answer").last).to_have_value("Quarterly results")
        submit.click()
        expect(card.get_by_text("<img src=x onerror=alert(1)>")).to_be_visible()
        expect(card.locator("img")).to_have_count(0)
        expect(card.get_by_role("button", name="Open")).to_have_count(0)
        assert page.evaluate("calls.filter(c => c.name === 'answer_decision').at(-1).arguments.answers") == {
            "teams": ["sales", "Finance"],
            "notes": "Quarterly results",
        }
        card.get_by_role("button", name="Skip").click()
        expect(card.get_by_role("status")).to_contain_text("Skipped")
        expect(card.get_by_text("Nothing waiting on you")).to_be_visible()
        assert page.evaluate("calls.filter(c => c.name === 'answer_decision').at(-1).arguments") == {
            "id": page.evaluate("last.id")
        }

        page.reload()
        card.get_by_role("button", name="Next").click()
        expect(card.get_by_text("Review the <draft>?")).to_be_visible()
        card.get_by_role("button", name="Previous").click()
        expect(card.get_by_text("Send the renewal quote to Dana?")).to_be_visible()
        card.get_by_role("button", name="Next").click()
        page.evaluate("stale = true")
        card.get_by_role("button", name="Refresh").click()
        expect(card.get_by_text("Send the renewal quote to Dana?")).to_be_visible()
        card.get_by_label("Send it").check()
        page.evaluate("pending.shift()")
        submit.click()
        expect(card.get_by_role("status")).to_contain_text("already closed")
        expect(card.get_by_text("Send the renewal quote to Dana?")).to_have_count(0)
        card.get_by_text("2 questions about the report").click()
        page.evaluate("pending.pop()")
        card.locator("body").evaluate("() => window.dispatchEvent(new Event('focus'))")
        expect(card.get_by_text("Review the <draft>?")).to_have_count(0)
        expect(submit).to_have_count(0)
        browser.close()


if __name__ == "__main__":
    check()
