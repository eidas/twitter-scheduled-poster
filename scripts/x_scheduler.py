"""X.com Web UI予約投稿モジュール: Playwrightによる操作.

ユーザーが開いているChromeにCDP（Chrome DevTools Protocol）で接続して操作する。
Chrome は --remote-debugging-port フラグ付きで起動し、X.comにログイン済みであること。

操作フロー:
  1. ログイン確認（未ログイン時はエラー）
  2. 投稿作成画面を開く
  3. テキストを入力
  4. メディアがあれば添付
  5. 予約日時を設定
  6. 予約確定
"""
import re
from datetime import datetime
from typing import Optional

from chrome_attacher import ChromeAttacher
from playwright.sync_api import (
    Browser,
    BrowserContext,
    Locator,
    Page,
    sync_playwright,
)
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout

# セレクタ定義（UI変更時はここを更新）。日本語UIのみ対応。
# 背後のホーム画面にも同じ aria-label の要素があるため、必ず composer / popover 内で探すこと。
# 詳細は references/x-selectors.md を参照
SELECTORS = {
    "home_indicator": 'a[href="/home"][aria-label="ホーム"]',
    "composer": '[role="dialog"][data-composer]',
    # 以下は composer 内
    "textbox": "textarea",
    "media_input": 'input[type="file"]',
    # 予約ポップオーバー（composer とは別の dialog）
    "dialog": '[role="dialog"]',
    "time_input": 'input[type="time"]',
    "selected_day": '[role="gridcell"][aria-selected="true"] button',
}

# ボタンのアクセシブルネーム
LABEL_OPEN_SCHEDULE = "ポストを予約"
LABEL_NEXT_MONTH = "翌月"
LABEL_CONFIRM_SCHEDULE = "予約設定"
MONTH_HEADER = re.compile(r"^(\d{4})年(\d{1,2})月$")
# 即時投稿の「ポスト」には決して一致しないこと
SUBMIT_SCHEDULED = re.compile(r"^予約")


class ScheduleUnconfirmedError(RuntimeError):
    """送信後に予約の成否を確認できなかった（再試行すると二重予約の恐れがある）."""


class XScheduler:
    """X.comの投稿予約をPlaywrightで操作するクラス.

    ユーザーが起動済みのChromeにCDPで接続して操作する。
    Chrome は --remote-debugging-port フラグ付きで起動されていること。
    """

    def __init__(self):
        self._playwright = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None
        self._logged_in = False

    def start(self):
        """ユーザーのChromeにCDPで接続する."""
        self._playwright = sync_playwright().start()
        attacher = ChromeAttacher()
        self._browser = attacher.connect(self._playwright)

        if not self._browser.contexts:
            raise RuntimeError("Chrome のコンテキストが見つかりません")
        self._context = self._browser.contexts[0]
        self._page = self._context.new_page()

    def stop(self):
        """操作用ページを閉じる（ブラウザは閉じない）."""
        if self._page:
            self._page.close()
        if self._playwright:
            self._playwright.stop()

    def ensure_logged_in(self) -> bool:
        """X.comにログイン済みか確認する（ログインは行わない）.

        Returns: ログイン済みなら True
        Raises: RuntimeError if not logged in
        """
        page = self._page
        page.goto("https://x.com/home", wait_until="domcontentloaded", timeout=60000)
        try:
            page.locator(SELECTORS["home_indicator"]).first.wait_for(timeout=15000)
            self._logged_in = True
            return True
        except PlaywrightTimeout:
            pass

        raise RuntimeError(
            "X.com にログインされていません。\n"
            "Chrome で https://x.com にアクセスしてログインしてから再実行してください。"
        )

    def schedule_post(
        self,
        text: str,
        scheduled_at: datetime,
        media_paths: Optional[list[str]] = None,
    ) -> bool:
        """投稿を予約設定する.

        Args:
            text: 投稿テキスト
            scheduled_at: 予約日時 (JST)
            media_paths: ローカルの画像/動画ファイルパスのリスト

        Returns: 成功なら True
        Raises:
            ScheduleUnconfirmedError: 送信後に成否を確認できない（再試行しないこと）
            RuntimeError: 送信前の失敗（再試行してよい）
        """
        if not self._logged_in:
            raise RuntimeError("ログインを確認していません。先に ensure_logged_in() を呼んでください。")

        try:
            composer = self._compose(self._page, text, media_paths)
            self._set_schedule_datetime(self._page, composer, scheduled_at)
            submit = composer.get_by_role("button", name=SUBMIT_SCHEDULED)
            # メディアのアップロード中は無効なので、押せるようになるまで待つ
            submit.click(trial=True, timeout=120000)
        except PlaywrightError as e:
            raise RuntimeError(
                "予約画面の操作に失敗しました（UI変更の可能性。"
                f"references/x-selectors.md を確認）: {e}"
            ) from e

        self._submit(self._page, submit, scheduled_at)
        return True

    def _compose(
        self, page: Page, text: str, media_paths: Optional[list[str]]
    ) -> Locator:
        """投稿画面を開いて本文とメディアを入力し、投稿画面の Locator を返す."""
        page.goto("https://x.com/compose/post", wait_until="domcontentloaded")
        composer = page.locator(SELECTORS["composer"])
        textbox = composer.locator(SELECTORS["textbox"])
        textbox.click(timeout=20000)
        page.keyboard.type(text, delay=30)
        if textbox.input_value() != text:
            raise RuntimeError("本文が正しく入力されませんでした")

        if media_paths:
            composer.locator(SELECTORS["media_input"]).set_input_files(media_paths)
        return composer

    def _set_schedule_datetime(self, page: Page, composer: Locator, dt: datetime):
        """予約ポップオーバーで日時を設定し、読み戻して一致を確認してから確定する.

        ポップオーバー内は座標クリックだと月切替アニメーション中に背景へ当たり
        閉じてしまうため、dispatch_event で要素に直接クリックを送る。
        """
        composer.get_by_role("button", name=LABEL_OPEN_SCHEDULE, exact=True).click()
        popover = page.locator(SELECTORS["dialog"]).filter(
            has=page.locator(SELECTORS["time_input"])
        )

        header = popover.get_by_role("button", name=MONTH_HEADER)
        match = MONTH_HEADER.match(header.get_attribute("aria-label") or "")
        if not match:
            raise RuntimeError("カレンダーの表示月を読み取れません")
        year, month = int(match[1]), int(match[2])
        while (year, month) < (dt.year, dt.month):
            popover.get_by_role(
                "button", name=LABEL_NEXT_MONTH, exact=True
            ).dispatch_event("click")
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)
            popover.get_by_role(
                "button", name=f"{year}年{month}月", exact=True
            ).wait_for(timeout=5000)

        day_label = f"{dt.year}年{dt.month}月{dt.day}日"
        popover.locator(
            f'button[aria-label^="{day_label}"]:not([disabled])'
        ).dispatch_event("click")
        time_input = popover.locator(SELECTORS["time_input"])
        time_input.fill(dt.strftime("%H:%M"))
        page.wait_for_timeout(500)

        actual_day = (
            popover.locator(SELECTORS["selected_day"]).get_attribute("aria-label") or ""
        )
        actual_time = time_input.input_value()
        if not actual_day.startswith(day_label) or actual_time != dt.strftime("%H:%M"):
            raise RuntimeError(
                f"予約日時が一致しません（指定: {dt:%Y-%m-%d %H:%M}、"
                f"画面: {actual_day} {actual_time}）"
            )

        popover.get_by_role(
            "button", name=LABEL_CONFIRM_SCHEDULE, exact=True
        ).dispatch_event("click")
        popover.wait_for(state="hidden", timeout=5000)

    def _submit(self, page: Page, submit: Locator, dt: datetime):
        """予約を送信し、指定日時入りの完了通知で成功を確認する."""
        toast = re.compile(
            rf"ポストは{dt.year}年{dt.month}月{dt.day}日\(.\)の"
            rf"{dt.hour}:{dt.minute:02d}に送信されます"
        )
        try:
            submit.click()
            page.get_by_text(toast).first.wait_for(timeout=20000)
        except PlaywrightError as e:
            raise ScheduleUnconfirmedError(
                "予約の成否を確認できませんでした。X.com の予約済みポストを確認してください: "
                f"{e}"
            ) from e
