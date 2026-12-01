from datetime import datetime

from app.domain import InvalidInputError
from app.max_adapter import Button, View
from app.sprint39 import REASONS, SAMARA, eligible_quote, money

DOC_LABELS = {"offer": "Оферта", "personal_data": "Обработка персональных данных", "external_ai": "Передача для ИИ-обработки"}
STATUSES = {"new": "Получено", "review": "На рассмотрении", "held": "Одобрено, ожидает проведения",
            "sent_to_provider": "Проверяется у платёжного сервиса", "declined": "Закрыто",
            "provider_failed": "Возврат отменён платёжным сервисом", "refunded": "Возврат подтверждён"}
O_STATUSES = {"paid": "Оплачен", "delivered": "Оплачен", "delivery_pending": "Ожидает выдачи",
              "refund_pending": "Возврат проверяется", "partially_refunded": "Частично возвращён", "refunded": "Возвращён"}


def _when(value):
    return datetime.fromisoformat(value).astimezone(SAMARA).strftime("%d.%m.%Y %H:%M")


def legal_panel(service, subject):
    docs = service.documents(subject)
    if not docs:
        return View("Редакции документов пока не активированы. Обработка новых фото недоступна.",
                    (Button("← В меню", "menu"),))
    return View("Мои данные и документы\nВыберите документ. Оферта и согласия — отдельные решения.",
                tuple(Button(f"{DOC_LABELS[d['kind']]} · {'принято' if accepted else 'не принято'}",
                             f"s39l:doc:{d['id']}", i) for i, (d, accepted) in enumerate(docs))
                + (Button("Выбрать, кто на фото", "s39l:source", 4), Button("← В меню", "menu", 5)))


def legal_action(service, settings, subject, action, event):
    parts = action.split(":")
    if parts == ["s39l", "open"]:
        return legal_panel(service, subject)
    if parts == ["s39l", "source"]:
        return View("Укажите, кто на фотографиях, до их отправки.",
                    (Button("Только я, мне есть 18", "s39l:own", 0), Button("Другие люди / ребёнок", "s39l:other", 1),
                     Button("← Назад", "s39l:open", 2)))
    if parts == ["s39l", "other"]:
        return View("Не присылайте фото или документы в бот. Для чужих и детских фото сначала "
                    "свяжитесь с поддержкой: она проверит основание и полномочия. "
                    "При отсутствии подтверждения можно обрезать чужие лица перед отправкой. "
                    "Поддержка: viner-89@mail.ru.",
                    (Button("← Назад", "s39l:open", 1),))
    if parts == ["s39l", "own"]:
        if not settings.legal_ai_route_approved:
            return View("Обработка новых фото пока недоступна.", (Button("← В меню", "menu"),))
        try:
            service.own_ticket(subject, event)
        except InvalidInputError:
            return legal_panel(service, subject)
        return View("Прикрепите одно или два своих фото в следующем сообщении. Разрешение действует 10 минут.",
                    (Button("← В меню", "menu"),))
    if len(parts) != 3:
        raise InvalidInputError("Unknown consent action")
    _, verb, doc_id = parts
    pair = next(((d, accepted) for d, accepted in service.documents(subject) if d["id"] == doc_id), None)
    if not pair:
        return legal_panel(service, subject)
    doc, accepted = pair
    if verb == "doc":
        decision = "Принимаю оферту" if doc["kind"] == "offer" else "Даю отдельное согласие"
        buttons = [Button("Открыть текст", doc["url"], 0)]
        if not accepted:
            buttons.extend((Button(decision, f"s39l:accept:{doc_id}", 1),
                            Button("Не принимаю", f"s39l:decline:{doc_id}", 2)))
        elif doc["kind"] != "offer":
            buttons.append(Button("Отозвать согласие", f"s39l:revoke:{doc_id}", 1))
        buttons.append(Button("← К моим данным", "s39l:open", 3))
        text = f"{DOC_LABELS[doc['kind']]} · редакция {doc['version']}."
        return View(text, tuple(buttons))
    service.decide(subject, doc_id, verb, event)
    return legal_panel(service, subject)


def _order_display(row, now):
    def show_until(value):
        if not value:
            return "прежние условия (новый срок не назначен)"
        dt = datetime.fromisoformat(value)
        from datetime import timedelta
        last_day = (dt.astimezone(SAMARA) - timedelta(seconds=1)).strftime("%d.%m.%Y")
        return last_day + (" · срок окончился, обратиться можно" if dt <= now else " включительно, Самара")
    edits = (f"использовано {row['consumed_credits']}, осталось {row['available_credits']}; "
             f"в работе {row['reserved_credits']}, возвращено {row['refunded_credits']}" if row["lot_id"] else "требуется сверка")
    originals = (f"использовано {row['orig_consumed']}, осталось {row['orig_available']}; "
                 f"в работе {row['orig_reserved']}, возвращено {row['orig_refunded']}" if row["lot_id"] else "требуется сверка")
    return (f"Покупка №{row['provider_invoice_id']}\n{money(row['amount_minor'])} · {_when(row['paid_at'])} Самара\n"
            f"Статус: {O_STATUSES.get(row['status'], 'Требуется сверка')}"
            f"{' · права удержаны до сверки возврата' if row['held'] else ''}\n"
            f"Обработки: {edits}\nОригиналы: {originals}\nСрок: {show_until(row['until_at'])}")


def purchases_action(service, subject, action, event):
    parts = action.split(":")
    verb = parts[1] if len(parts) > 1 else ""
    if verb == "list":
        page = int(parts[2]) if len(parts) == 3 and parts[2].isdecimal() else 0
        if page > 10000:
            raise InvalidInputError("Invalid purchase page")
        orders = service.orders(subject, page)
        buttons = [Button(f"№{o['provider_invoice_id']} · {money(o['amount_minor'])} · {_when(o['paid_at'])[:10]}",
                          f"s39p:order:{o['public_token']}", i) for i, o in enumerate(orders[:5])]
        if page:
            buttons.append(Button("← Предыдущие", f"s39p:list:{page-1}", 5))
        if len(orders) > 5:
            buttons.append(Button("Дальше →", f"s39p:list:{page+1}", 5))
        buttons.append(Button("← В меню", "menu", 6))
        service.discard_draft(subject)
        return View("Мои покупки" if orders else "На этой странице нет покупок.", tuple(buttons))
    if verb == "submit":
        ref = service.file_case(subject, event)
        return submitted(ref)
    if verb == "cancel":
        service.discard_draft(subject)
        return View("Черновик закрыт.", (Button("Мои покупки", "s39p:list"),))
    if len(parts) < 3:
        raise InvalidInputError("Invalid purchase action")
    token = parts[2]
    o = service.order(subject, token)
    if not o:
        return View("Заказ не найден.", (Button("Мои покупки", "s39p:list"),))
    back = Button("← К покупке", f"s39p:order:{token}", 6)
    if verb == "order":
        service.discard_draft(subject)
        return View(_order_display(o, service.now()),
                    (Button("Запросить возврат", f"s39p:refund:{token}", 0),
                     Button("Сообщить о проблеме", f"s39p:problem:{token}", 1),
                     Button("История заявлений", f"s39p:history:{token}", 2),
                     Button("← Мои покупки", "s39p:list", 3)))
    if verb == "history":
        lines = ["История заявлений"]
        for r in service.history(subject, token):
            lines.append(f"{_when(r['created_at'])} · {r['id'][-8:]} · {STATUSES[r['status']]}")
        return View("\n".join(lines) if len(lines) > 1 else "Заявлений пока нет.", (back,))
    if verb in {"refund", "problem"}:
        return View("Выберите причину обращения.", tuple(
            Button(label, f"s39p:reason:{token}:{verb}:{key}", i)
            for i, (key, label) in enumerate(REASONS.items())) + (back,))
    if verb == "reason" and len(parts) == 5:
        service.draft(subject, token, parts[3], parts[4])
        quote = eligible_quote(o)
        value = money(quote) if quote is not None else "ручная оценка"
        return View(f"Покупка №{o['provider_invoice_id']}. Предварительный возврат за неиспользованные права: {value}. "
                    "Это не решение по претензии. Пришлите необязательный комментарий одним сообщением до 400 символов "
                    "без личных реквизитов или отправьте без комментария.",
                    (Button("Отправить без комментария", "s39p:submit", 0), Button("Отмена", "s39p:cancel", 1)))
    raise InvalidInputError("Unknown purchase action")


def submitted(ref):
    return View(f"Обращение {ref[-8:]} зарегистрировано. Решение сообщим в этом чате.",
                (Button("Мои покупки", "s39p:list"),))
