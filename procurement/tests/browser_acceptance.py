from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
import os
import re
import time

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.db import connections
from playwright.sync_api import expect, sync_playwright

from procurement.models import Card
from procurement.operations import apply_training
from procurement.source import SourceError

from .test_stories import OCID, source_fixture


class BrowserAcceptance(StaticLiveServerTestCase):
    def setUp(self):
        self.playwright = sync_playwright().start()
        self.addCleanup(self.playwright.stop)
        browser_options = {"channel": os.environ["TENDER_BROWSER"]} if os.getenv("TENDER_BROWSER") else {}
        self.browser = self.playwright.chromium.launch(**browser_options)
        self.addCleanup(self.browser.close)
        self.context = self.browser.new_context(viewport={"width": 1366, "height": 768}, locale="ru-RU")
        self.addCleanup(self.context.close)
        self.errors = []
        self.remote = []
        def block_remote(route):
            if route.request.url.startswith(self.live_server_url + "/"):
                route.continue_()
            else:
                self.remote.append(route.request.url)
                route.abort()
        self.context.route("**/*", block_remote)
        self.page = self.context.new_page()
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.on("console", lambda message: self.errors.append(message.text)
                     if message.type in ("error", "warning") else None)

    @staticmethod
    def in_db(action):
        # The synchronous Playwright wrapper owns an asyncio loop on this thread.
        def run():
            try:
                return action()
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(run).result(timeout=10)

    def launch_demo(self):
        self.page.goto(self.live_server_url)
        self.page.get_by_role("button", name="Открыть демо").click()
        expect(self.page.get_by_role("heading", level=1)).to_contain_text("777_26")
        self.page.get_by_role("button", name="Получить новую редакцию").click()
        expect(self.page.locator("#response")).to_have_text("Публикации получены. Проверьте изменения сроков.")
        self.page.wait_for_function("document.querySelector('#plan-effect').textContent.includes('Илье')")
        card_id = self.page.url.split("/")[-2]
        return self.in_db(lambda: Card.objects.get(pk=card_id))

    def test_demo_keyboard_mobile_price_history_and_offline(self):
        with patch("procurement.source.read_package", side_effect=SourceError(
                "Связь с Find a Tender недоступна.", status=503, code="source_network")) as remote:
            started = time.monotonic()
            card = self.launch_demo()
            expect(self.page.get_by_role("heading", name="Что изменилось")).to_be_in_viewport()
            expect(self.page.locator(".plan-date")).to_contain_text("22.01.2026, 10:00 UTC+00:00")
            expect(self.page.locator(".plan-date")).to_be_in_viewport()
            plan_button = self.page.get_by_role("button", name="Согласовать перенос")
            expect(plan_button).to_be_in_viewport()
            expect(self.page.locator("#plan-effect")).to_contain_text("100,00 GBP")
            target = os.getenv("TENDER_SCREENSHOT")
            if target:
                Path(target).parent.mkdir(parents=True, exist_ok=True)
                self.page.screenshot(path=target, animations="disabled")
            for width in (320, 390, 768, 1024, 1440, 1366):
                with self.subTest(width=width):
                    self.page.set_viewport_size({"width": width, "height": 768})
                    self.assertTrue(self.page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"))
                    expect(self.page.locator("#plan-effect")).to_be_visible()
            field = self.page.get_by_label("Предлагаемая дата подачи")
            field.fill("2026-01-23T10:00")
            expect(self.page.locator("#plan-effect")).to_contain_text("Цена действует на дату подачи")
            self.page.reload()
            expect(self.page.locator(".plan-date")).to_contain_text("22.01.2026, 10:00")
            self.assertFalse(self.in_db(card.decisions.exists))
            expect(self.page.locator("#plan-effect")).to_contain_text("Илье")
            field.focus()
            for _ in range(10):
                self.page.keyboard.press("Tab")
                if plan_button.evaluate("(button) => button === document.activeElement"):
                    break
            expect(plan_button).to_be_focused()
            self.page.keyboard.press("Enter")
            expect(self.page.locator("#response")).to_have_text("Дата подачи согласована.")
            expect(self.page.locator("#task-price")).to_contain_text("Требует перепроверки")

            role = self.page.get_by_label("Действую как")
            role.focus()
            role.press("ArrowDown")
            expect(self.page).to_have_url(re.compile(r"\?as=ilya$"))
            self.assertLess(time.monotonic() - started, 60)
            expect(self.page.locator(".notifications")).to_contain_text("Илья")
            self.page.get_by_role("link", name="Открыть задачу цены").click()
            expect(self.page.locator("#task-price")).to_be_focused()
            self.page.set_viewport_size({"width": 390, "height": 844})
            self.page.get_by_label("Цена за единицу, GBP").fill("101,50")
            self.page.get_by_label("Действует по").fill("2026-01-28")
            self.page.get_by_role("button", name="Подтвердить цену").click()
            expect(self.page.locator("#response")).to_have_text("Цена подтверждена.")
            self.page.reload()
            expect(self.page.locator("#task-price")).to_contain_text("101,50 GBP")
            expect(self.page.locator(".notifications")).to_contain_text("Пересмотр закрыт")
            self.page.locator(".history-item summary").filter(has_text="Подтверждена закупочная цена").first.click()
            expect(self.page.locator(".history-item[open]")).to_contain_text("100,00 GBP до 23.01.2026")
            expect(self.page.locator(".history-item[open]")).to_contain_text("101,50 GBP до 28.01.2026")
            expect(self.page.locator(".history-item[open]").get_by_role("link", name="086076-2025").first).to_be_visible()
            remote.assert_not_called()
        self.assertEqual(self.remote, [])
        self.assertEqual(self.errors, [])

    def test_two_tabs_keep_candidate_on_changed_conditions(self):
        card = self.launch_demo()
        self.in_db(lambda: apply_training(card.pk, "third"))
        self.page.get_by_role("button", name="Согласовать перенос").click()
        expect(self.page.locator("#response")).to_contain_text("изменилась в другой вкладке")
        self.page.get_by_role("button", name="Обновить расчёт").click()
        expect(self.page.get_by_label("Предлагаемая дата подачи")).to_have_value("2026-01-26T10:00")
        expect(self.page.locator("#plan-effect")).to_contain_text("раньше официального срока")
        expect(self.page.get_by_role("button", name="Согласовать перенос")).to_be_disabled()
        self.assertFalse(self.in_db(card.decisions.exists))

    def test_public_failure_keeps_successful_values_visible(self):
        self.page.goto(self.live_server_url)
        with patch("procurement.source.read_package", side_effect=source_fixture):
            self.page.get_by_label("Ссылка Find a Tender или OCID").fill(OCID)
            self.page.get_by_role("button", name="Открыть карточку").click()
            expect(self.page.get_by_role("heading", level=1)).to_contain_text("777_26")
        check = self.page.locator(".source-meta-item").filter(has_text="Проверка")
        recorded = check.inner_text()
        with patch("procurement.source.read_package", side_effect=SourceError(
                "Связь с Find a Tender недоступна.", status=503, code="source_network")):
            self.page.get_by_role("button", name="Проверить обновления").click()
            expect(self.page.locator("#response")).to_contain_text("Связь с Find a Tender недоступна")
        expect(check).to_have_text(recorded)
        expect(self.page.locator(".effective").first).to_contain_text("26.01.2026, 12:00")
        with patch("procurement.source.read_package", side_effect=source_fixture):
            self.page.get_by_role("button", name="Проверить обновления").click()
            expect(self.page.locator("#response")).to_have_text("Новых редакций нет.")
