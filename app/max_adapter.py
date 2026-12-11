"""MAX-facing interaction contract, independent of a concrete MAX transport SDK."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, Sequence

from app.database import Database
from app.commerce import SMALL_PACKAGE, MEDIUM_PACKAGE, LARGE_PACKAGE, continuation_package
from app.demo_service import DeliverPreview, DemoService, iso, utc_now
from app.domain import DemoGenerationResult, DemoSessionInfo, InvalidInputError
from app.pd_consent import accepted, load_consent, offer_accepted, photo_requires_consent, photo_scope
from app.scenarios import SCENARIOS


WELCOME_TEXT = (
    "Что хотите сделать с фотографией?\n\n"
    "📎 Чтобы начать, прикрепите фотографию через скрепку внизу чата "
    "и в подписи напишите, что нужно изменить.\n\n"
    "Можно загрузить до 2 фотографий для одной обработки.\n\n"
    "Примеры:\n"
    "• убрать фон\n"
    "• поменять одежду\n"
    "• улучшить качество\n"
    "• заменить лицо\n"
    "• сделать фото на памятник"
)

UPLOAD_LEGAL_NOTICE = (
    "🔒 Прикрепляя фото, вы подтверждаете, что вправе его использовать и "
    "дали необходимые согласия на обработку изображения. Фото передаётся "
    "AI-провайдеру только для выполнения обработки."
)

UPLOAD_INSTRUCTION_TEXT = (
    "Прикрепите фотографию через скрепку 📎 и в подписи напишите, "
    "что хотите изменить.\n\n"
    "Можно загрузить до 2 фотографий для одной обработки.\n\n"
    + UPLOAD_LEGAL_NOTICE
)

NEW_SOURCE_INSTRUCTION_TEXT = (
    "📷 Загрузите другое фото для обработки.\n\n"
    "Прикрепите фотографию через скрепку 📎 и в подписи напишите, "
    "что нужно изменить.\n\n"
    "Можно загрузить до 2 фотографий для одной обработки.\n\n"
    + UPLOAD_LEGAL_NOTICE
)

LEGAL_TEXT = (
    "Фото передаётся внешнему AI-провайдеру для обработки. "
    "Загружая фотографию, вы подтверждаете право на её использование "
    "и принимаете условия сервиса."
)

SMALL_PURCHASE_BUTTON_TEXT = "Купить за 49 ₽"
MEDIUM_PURCHASE_BUTTON_TEXT = "Купить за 490 ₽"
LARGE_PURCHASE_BUTTON_TEXT = "Купить за 1990 ₽"
PURCHASE_OPTIONS_TEXT = (
    "Выберите вариант:\n\n"
    "⚡ 2 обработки + 1 оригинал — 49 ₽\n\n"
    "✨ 22 обработки + 11 оригиналов — 490 ₽\n\n"
    "💎 100 обработок + 50 оригиналов — 1990 ₽"
)
REFERRAL_V2_BUTTON = "🎁 Пригласить друга — получить 4 обработки и 2 оригинала"


def referral_button_text(v2: bool, grants_enabled: bool = True) -> str:
    if not grants_enabled:
        return "🎁 Пригласить друга"
    return REFERRAL_V2_BUTTON if v2 else "🎁 Пригласить друга — получить +2 обработки"


def _main_referral(view, v2, grants_enabled):
    if not v2:
        return view
    block = ("🎁 Пригласите друга: ему — 2 бесплатные обработки и 1 оригинал.\n"
             "Вам — 4 обработки и 2 оригинала после его первой успешной обработки.") if grants_enabled else "🎁 Начисление новых реферальных бонусов временно приостановлено."
    return View(view.text + "\n\n" + block,
                view.buttons + (Button(referral_button_text(True, grants_enabled), "referral:open"),))


@dataclass(frozen=True)
class Button:
    text: str
    action: str
    row: int | None = None
    kind: str = "auto"


@dataclass(frozen=True)
class View:
    text: str
    buttons: tuple[Button, ...]


_PACKAGE_SUFFIXES = {SMALL_PACKAGE.code: "", MEDIUM_PACKAGE.code: ":medium", LARGE_PACKAGE.code: ":large"}


def purchase_action(product_code: str, kind: str = "offer") -> str:
    continuation_package(product_code)
    if kind not in {"buy", "offer"}:
        raise ValueError("Invalid purchase action")
    return f"package:{kind}{_PACKAGE_SUFFIXES[product_code]}"


def purchase_buttons(kind: str = "offer", *, exclude: str | None = None) -> tuple[Button, ...]:
    return tuple(Button(f"Купить за {continuation_package(code).price_minor // 100} ₽",
                        purchase_action(code, kind))
                 for code in _PACKAGE_SUFFIXES if code != exclude)


def upload_legal_buttons() -> tuple[Button, ...]:
    return (
        Button(
            "📄 Публичная оферта",
            "https://ravuna.ru/legal/offer.html",
            0,
        ),
        Button(
            "🔐 Обработка персональных данных",
            "https://ravuna.ru/legal/personal-data.html",
            0,
        ),
        Button("← Назад", "nav:back:main", 1),
    )


class MaxTransport(Protocol):
    def send_image(
        self,
        platform_user_id: str,
        image: Path,
        caption: str,
        buttons: Sequence[Button],
    ) -> str | None: ...


def upload_view() -> View:
    return View(
        UPLOAD_INSTRUCTION_TEXT,
        upload_legal_buttons(),
    )


def new_source_view() -> View:
    return View(
        NEW_SOURCE_INSTRUCTION_TEXT,
        upload_legal_buttons(),
    )


def main_menu(
    remaining: int,
    originals: int,
    payment_url: str | None = None,
    payment_status_action: str | None = None,
    *, referral_v2_enabled: bool = False, referral_promos_enabled: bool = True,
) -> View:
    balance_text = (
        "Ваш баланс:\n"
        f"⚡ Обработки: {remaining}\n"
        f"🖼 Оригиналы без водяного знака: {originals}"
    )
    if remaining == 0:
        text = (
            WELCOME_TEXT
            + "\n\n"
            + balance_text
            + "\n\nУ вас закончились обработки.\n"
            "Чтобы обработать новую фотографию, выберите подходящий вариант."
            "\n\n"
            + PURCHASE_OPTIONS_TEXT
            + (
                "\n\nРазовая покупка. Автосписаний и подписки нет."
                "\n\nПосле подтверждения оплаты баланс обновится автоматически "
                "в течение нескольких секунд."
                if payment_url
                else ""
            )
        )
        buttons = (
            Button(SMALL_PURCHASE_BUTTON_TEXT, payment_url or "package:buy"),
            *purchase_buttons("buy", exclude=SMALL_PACKAGE.code),
            Button("📁 Мои работы", "studio:works"),
            Button("📄 Публичная оферта", "https://ravuna.ru/legal/offer.html"),
            Button(
                "🔐 Обработка персональных данных",
                "https://ravuna.ru/legal/personal-data.html",
            ),
        )
        return _main_referral(View(text, buttons), referral_v2_enabled, referral_promos_enabled)
    text = WELCOME_TEXT + "\n\n" + balance_text
    return _main_referral(View(
        text,
        (
            Button("💳 Купить обработки", "package:choose"),
            Button("📁 Мои работы", "studio:works"),
            Button(
                "📄 Публичная оферта",
                "https://ravuna.ru/legal/offer.html",
            ),
            Button(
                "🔐 Обработка персональных данных",
                "https://ravuna.ru/legal/personal-data.html",
            ),
        ),
    ), referral_v2_enabled, referral_promos_enabled)


def legal_view() -> View:
    return View(
        LEGAL_TEXT,
        (
            Button("Условия", "legal:offer"),
            Button("Приватность", "legal:privacy"),
            Button("✨ Идеи", "catalog:ideas"),
            Button("📂 Мои работы", "studio:works"),
            Button("← Назад", "menu"),
        ),
    )


def legal_details_view() -> View:
    return legal_view()


def settings_view() -> View:
    return View(
        "ℹ️ О сервисе\n\nУсловия использования и приватность.",
        (
            Button("Условия", "legal:offer"),
            Button("Приватность", "legal:privacy"),
            Button("✨ Идеи", "catalog:ideas"),
            Button("📂 Мои работы", "studio:works"),
            Button("← Назад", "menu"),
        ),
    )


def photoshoot_catalog() -> View:
    return View(
        "✨ Готовые фотосессии\n\nВыберите образ.",
        (
            Button("В уютном кафе", "scenario:cafe"),
            Button("На пляже", "scenario:beach"),
            Button("С питомцем", "scenario:cat"),
            Button("← Назад", "menu"),
        ),
    )


IDEA_CATEGORIES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("work", "Для работы", ("работа", "другое")),
    ("photoshoots", "Фотосессии", ("фотосессия",)),
    ("backgrounds", "Фоны", ("фоны", "улучшение")),
    ("outfit", "Одежда и образ", ("мужские образы", "женские образы")),
    ("restoration", "Восстановление", ("восстановление",)),
    ("enhancement", "Улучшение", ("улучшение",)),
    ("holidays", "Праздники", ("праздники",)),
    ("family", "Семья", ("семья",)),
    ("travel", "Путешествия", ("путешествия",)),
)


def ideas_catalog() -> View:
    return View(
        "✨ Идеи\n\nВыберите категорию.",
        tuple(Button(label, f"ideas:{slug}") for slug, label, _ in IDEA_CATEGORIES)
        + (Button("← Назад", "menu"),),
    )


def scenario_catalog(category_slug: str | None = None) -> View:
    selected_categories: tuple[str, ...] | None = None
    category_title = "Готовые идеи"
    if category_slug:
        match = next(
            (entry for entry in IDEA_CATEGORIES if entry[0] == category_slug), None
        )
        if match is not None:
            _, category_title, selected_categories = match
    buttons = tuple(
        Button(scenario.title, f"scenario:{scenario.id}")
        for scenario in sorted(SCENARIOS, key=lambda value: value.sort_order)
        if scenario.active and (
            selected_categories is None or scenario.category in selected_categories
        )
    )
    if not buttons:
        return View(
            f"✨ {category_title}\n\nНовые идеи скоро появятся.",
            (Button("← Назад", "catalog:ideas"),),
        )
    return View(
        f"✨ {category_title}\n\nВыберите идею.",
        buttons + (Button("← Назад", "catalog:ideas"),),
    )


def studio_menu_contract() -> View:
    """Future navigation contract; no MAX routing is attached yet."""
    return View(
        "📂 Мои работы",
        (
            Button("📂 Мои работы", "studio:works"),
            Button("⭐ Избранное", "studio:favorites"),
            Button("Последние", "studio:recent"),
            Button("Коллекции", "studio:collections"),
            Button("🗑 Корзина", "studio:trash"),
            Button("← Назад", "nav:back:main"),
        ),
    )


def result_actions(remaining: int, *, referral_v2_enabled: bool = False, referral_promos_enabled: bool = True) -> View:
    text = (
        "Готово ✨\n"
        "Хотите ещё 2 обработки бесплатно?\n"
        "Пригласите друга — бонус начислится после его первой обработки."
    )
    if referral_v2_enabled:
        text = ("Готово ✨\n🎁 Пригласите друга: после его первой успешной обработки "
                "получите 4 обработки и 2 оригинала.") if referral_promos_enabled else "Готово ✨\nНовые реферальные бонусы временно приостановлены."
    if not referral_promos_enabled:
        text = "Готово ✨\nНовые реферальные бонусы временно приостановлены."
    invitation_label = referral_button_text(referral_v2_enabled, referral_promos_enabled)
    if remaining <= 0:
        text += "\n\n" + PURCHASE_OPTIONS_TEXT
        return View(
            text,
            (
                Button("⬇️ Получить оригинал", "result:unlock", 0),
                Button(SMALL_PURCHASE_BUTTON_TEXT, "package:offer", 1),
                Button(MEDIUM_PURCHASE_BUTTON_TEXT, "package:offer:medium", 2),
                Button(
                    LARGE_PURCHASE_BUTTON_TEXT,
                    "package:offer:large",
                    3,
                ),
                Button(
                    invitation_label,
                    "result:share",
                    4,
                ),
                Button("⭐ Оценить", "result:rate", 5),
                Button("📁 Мои работы", "studio:works", 6),
                Button("← Назад", "nav:back:main", 7),
            ),
        )
    return View(
        text,
        (
            Button("⬇️ Получить оригинал", "result:unlock", 0),
            Button("✏️ Исправить", "result:correct", 1),
            Button("📷 Другое фото", "new:source", 1),
            Button(
                invitation_label,
                "result:share",
                2,
            ),
            Button("⭐ Оценить", "result:rate", 3),
            Button("📁 Мои работы", "studio:works", 4),
            Button("← Назад", "nav:back:main", 5),
        ),
    )


def paid_actions() -> tuple[Button, ...]:
    return (
        Button("📥 Скачать оригинал", "result:unlock"),
        Button("📷 Другая фотография", "new:source"),
        Button("📁 Мои работы", "studio:works"),
        Button("← Назад", "nav:back:work"),
    )


def delivered_actions() -> tuple[Button, ...]:
    return (
        Button("📷 Обработать другую фотографию", "new:source"),
        Button("📁 Мои работы", "studio:works"),
        Button("← Назад", "nav:back:work"),
    )


def retry_delivery_actions() -> tuple[Button, ...]:
    return (
        Button("🔁 Повторить скачивание", "result:unlock"),
        Button("📷 Другая фотография", "new:source"),
        Button("📁 Мои работы", "studio:works"),
        Button("← Назад", "nav:back:work"),
    )


def delete_confirmation_view() -> View:
    return View(
        "Переместить работу в корзину?",
        (
            Button("🗑 Удалить", "delete:confirm"),
            Button("← Назад", "delete:cancel"),
        ),
    )


def gallery_item_actions(remaining: int = 1, *, referral_v2_enabled: bool = False, referral_promos_enabled: bool = True) -> tuple[Button, ...]:
    invitation_label = referral_button_text(True, referral_promos_enabled) if referral_v2_enabled else "🎁 Поделиться и получить бонус"
    if remaining <= 0:
        return (
            Button("⬇ Получить оригинал", "result:unlock"),
            Button(invitation_label, "result:share"),
            Button(SMALL_PURCHASE_BUTTON_TEXT, "package:offer"),
            Button(MEDIUM_PURCHASE_BUTTON_TEXT, "package:offer:medium"),
            Button(
                LARGE_PURCHASE_BUTTON_TEXT,
                "package:offer:large",
            ),
            Button("Ещё", "work:more"),
            Button("← Назад", "nav:back:works"),
        )
    return (
        Button("⬇ Получить оригинал", "result:unlock"),
        Button(invitation_label, "result:share"),
        Button("✏️ Исправить", "result:correct"),
        Button("🎲 Другой вариант", "result:repeat"),
        Button("Ещё", "work:more"),
        Button("← Назад", "nav:back:works"),
    )


def gallery_more_actions() -> View:
    return View(
        "Действия с работой",
        (
            Button("⭐ В избранное", "result:favorite"),
            Button("Сделать основной", "work:main"),
            Button("🗑 В корзину", "result:delete"),
            Button("← Назад", "nav:back:work"),
        ),
    )


class MaxDemoAdapter:
    """Maps MAX identities and actions to the tested domain service."""

    platform = "max"

    def __init__(self, service: DemoService, database: Database, transport: MaxTransport) -> None:
        self.service = service
        self.database = database
        self.transport = transport

    def record_consent(
        self,
        platform_user_id: str,
        *,
        offer: bool,
        personal_data: bool,
        image_rights: bool,
        external_ai: bool,
        appearance_change: bool,
    ) -> None:
        if not all((offer, personal_data, image_rights, external_ai, appearance_change)):
            raise InvalidInputError("All required confirmations must be accepted before upload")
        with self.database.transaction() as connection:
            connection.execute(
                """INSERT INTO legal_consents(
                       platform,platform_user_id,offer_accepted,personal_data_accepted,
                       image_rights_confirmed,external_ai_acknowledged,
                       appearance_change_acknowledged,accepted_at
                   ) VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(platform,platform_user_id) DO UPDATE SET
                       offer_accepted=excluded.offer_accepted,
                       personal_data_accepted=excluded.personal_data_accepted,
                       image_rights_confirmed=excluded.image_rights_confirmed,
                       external_ai_acknowledged=excluded.external_ai_acknowledged,
                       appearance_change_acknowledged=excluded.appearance_change_acknowledged,
                       accepted_at=excluded.accepted_at""",
                (self.platform, platform_user_id, 1, 1, 1, 1, 1, iso(utc_now())),
            )

    def ensure_account(self, platform_user_id: str) -> str:
        return self.service.ensure_user(self.platform, platform_user_id)

    def _require_consent(self, platform_user_id: str) -> None:
        settings = self.service.settings
        with self.database.read() as connection:
            if photo_requires_consent(connection, settings, platform_user_id):
                if (offer_accepted(connection, platform_user_id) and
                        accepted(connection, platform_user_id, load_consent(settings), photo_scope(settings))):
                    return
                raise InvalidInputError("Current photo processing consent is required")
            consent = connection.execute(
                """SELECT * FROM legal_consents WHERE platform=? AND platform_user_id=?
                   AND offer_accepted=1 AND personal_data_accepted=1
                   AND image_rights_confirmed=1 AND external_ai_acknowledged=1
                   AND appearance_change_acknowledged=1""",
                (self.platform, platform_user_id),
            ).fetchone()
        if consent is None:
            raise InvalidInputError("Legal confirmation is required before photo upload")

    def start_demo(self, platform_user_id: str, source: Path) -> DemoSessionInfo:
        self._require_consent(platform_user_id)
        return self.service.start_session(self.platform, platform_user_id, source)

    def start_demo_with_implicit_consent(
        self, platform_user_id: str, source: Path
    ) -> DemoSessionInfo:
        """Persist and validate the photo before recording upload-based consent."""

        session = self.service.start_session(self.platform, platform_user_id, source)
        accepted_at = iso(utc_now())
        with self.database.transaction() as connection:
            connection.execute(
                """INSERT INTO legal_consents(
                       platform,platform_user_id,offer_accepted,personal_data_accepted,
                       image_rights_confirmed,external_ai_acknowledged,
                       appearance_change_acknowledged,accepted_at
                   ) VALUES(?,?,?,?,?,?,?,?)
                   ON CONFLICT(platform,platform_user_id) DO UPDATE SET
                       offer_accepted=excluded.offer_accepted,
                       personal_data_accepted=excluded.personal_data_accepted,
                       image_rights_confirmed=excluded.image_rights_confirmed,
                       external_ai_acknowledged=excluded.external_ai_acknowledged,
                       appearance_change_acknowledged=excluded.appearance_change_acknowledged,
                       accepted_at=excluded.accepted_at""",
                (self.platform, platform_user_id, 1, 1, 1, 1, 1, accepted_at),
            )
            documents = connection.execute(
                """SELECT document_type,version FROM max_legal_documents
                   WHERE required=1 AND active=1"""
            ).fetchall()
            for document in documents:
                connection.execute(
                    """INSERT OR IGNORE INTO max_legal_acceptances(
                           platform_user_id,document_type,document_version,accepted_at
                       ) VALUES(?,?,?,?)""",
                    (
                        platform_user_id,
                        document["document_type"],
                        document["version"],
                        accepted_at,
                    ),
                )
        return session

    def resume_demo(self, platform_user_id: str) -> DemoSessionInfo | None:
        self._require_consent(platform_user_id)
        return self.service.resume_session(self.platform, platform_user_id)

    def add_secondary_source(self, session_id: str, source: Path) -> Path:
        return self.service.add_secondary_source(session_id, source)

    def generate(
        self,
        platform_user_id: str,
        session_id: str,
        prompt: str,
        event_id: str,
        scenario_id: str | None = None,
        correction: bool = False,
        repeat: bool = False,
        parent_version_id: str | None = None,
        delivery_override: DeliverPreview | None = None,
    ) -> DemoGenerationResult:
        self._require_consent(platform_user_id)
        def deliver(preview: Path, _attempt_id: str) -> bool:
            return bool(self.transport.send_image(
                platform_user_id,
                preview,
                "Это демо с водяным знаком.",
                (),
            ))

        return self.service.generate(
            session_id,
            prompt,
            event_id,
            scenario_id=scenario_id,
            correction=correction,
            repeat=repeat,
            delivery_override=delivery_override or deliver,
            parent_version_id=parent_version_id,
            before_provider=lambda: self._require_consent(platform_user_id),
        )

    def delete(self, session_id: str) -> None:
        self.service.delete_session(session_id)

    def unlock(self, attempt_id: str, event_id: str) -> str:
        return self.service.unlock_original(attempt_id, f"max:{event_id}")
