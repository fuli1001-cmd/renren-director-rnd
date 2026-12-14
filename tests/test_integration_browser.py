"""Optional Chromium end-to-end check; never contacts external models."""

from contextlib import ExitStack
import os
from pathlib import Path
import tempfile
import unittest

from test_integration_http import RunningApp, SHORT_STORY


@unittest.skipUnless(os.environ.get("RENREN_BROWSER_TEST") == "1",
                     "set RENREN_BROWSER_TEST=1 to run real Chromium")
class BrowserSmoke(unittest.TestCase):
    def test_create_play_download_restore_delete(self):
        from playwright.sync_api import expect, sync_playwright

        with tempfile.TemporaryDirectory(prefix="renren-browser-") as directory, ExitStack() as stack:
            app = RunningApp(Path(directory))
            stack.callback(app.close)
            app.start()
            with sync_playwright() as playwright:
                options = {}
                executable = os.environ.get("RENREN_CHROMIUM")
                if executable:
                    options["executable_path"] = executable
                browser = playwright.chromium.launch(**options)
                try:
                    page = browser.new_page(viewport={"width": 390, "height": 820},
                                            accept_downloads=True)
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    # Browser traffic remains in the local app, including any future
                    # accidental external subresource references.
                    page.route("**/*", lambda route: (route.continue_()
                               if route.request.url.startswith(app.origin + "/") else route.abort()))
                    page.goto(app.origin + "/")
                    page.locator("#create").click()
                    expect(page.locator("#submit")).to_have_text("预估")
                    page.locator("#story").fill(SHORT_STORY)
                    page.locator("#submit").click()
                    expect(page.locator("#estimate")).to_be_visible()
                    expect(page.locator("#submit")).to_have_text("确认")
                    page.locator("#title").fill("门把上的手")
                    expect(page.locator("#estimate")).to_be_hidden()
                    expect(page.locator("#submit")).to_have_text("预估")
                    page.locator("#submit").click()
                    expect(page.locator("#submit")).to_have_text("确认")
                    page.locator("#submit").click()
                    expect(page.locator("#creator")).to_be_hidden()

                    card = page.locator(".card").filter(has_text="门把上的手")
                    expect(card).to_have_count(1, timeout=10000)
                    play = card.locator("[data-action='play']")
                    expect(play).to_be_visible(timeout=100000)
                    play.click()
                    expect(page.locator("video")).to_be_visible()
                    page.wait_for_function(
                        """() => { const v = document.querySelector('video');
                        return v && v.readyState >= 2 && !v.error; }""",
                        timeout=15000
                    )
                    page.locator("video").evaluate("v => { v.muted = true; return v.play(); }")
                    page.wait_for_function("document.querySelector('video').currentTime > 0.2",
                                           timeout=12000)
                    page.locator("video").evaluate("v => { v.currentTime = Math.max(v.duration - 1, 0); }")
                    page.wait_for_function("document.querySelector('video').currentTime > 1",
                                           timeout=10000)
                    page.locator("#close:visible").click()

                    with page.expect_download() as received:
                        card.locator("[data-action='download']").click()
                    download = received.value
                    self.assertIsNone(download.failure())
                    self.assertTrue(download.suggested_filename.endswith(".mp4"))

                    page.set_viewport_size({"width": 1280, "height": 800})
                    card.locator("[data-action='trash']").click()
                    page.locator("#confirm-action").click()
                    expect(card).to_have_count(0)
                    page.locator("#trash").click()
                    card.locator("[data-action='restore']").click()
                    expect(card).to_have_count(0)
                    page.locator("#library").click()
                    card.locator("[data-action='trash']").click()
                    page.locator("#confirm-action").click()
                    page.locator("#trash").click()
                    card.locator("[data-action='purge']").click()
                    page.locator("#confirm-action").click()
                    expect(card).to_have_count(0)
                    self.assertEqual(errors, [])
                finally:
                    browser.close()

