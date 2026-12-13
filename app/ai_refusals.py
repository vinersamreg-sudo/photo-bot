"""Translate explicit provider refusals. Only fixed labels may leave the adapter."""

import re


_EXPLANATIONS = {
    "minors": ("ИИ отклонил запрос из-за ограничения на изображения несовершеннолетних. "
               "Попробуйте фото, на котором только взрослые."),
    "characters": ("ИИ не может использовать в этой сцене персонажей, защищённых авторским правом. "
                   "Попробуйте описать своего персонажа: его внешность, одежду и движения."),
    "copyright": ("ИИ отклонил запрос из-за ограничений авторского права. "
                  "Попробуйте использовать собственные материалы или придумать другую сцену."),
    "public_figures": ("ИИ отклонил запрос из-за ограничения на изображения публичных людей. "
                       "Попробуйте сцену с вымышленным человеком."),
    "violence": "ИИ отметил тему насилия. Попробуйте сцену без насилия.",
    "sexual": "ИИ отметил откровенное содержание. Попробуйте нейтральную сцену.",
    "harassment": "ИИ отметил признаки травли. Попробуйте сцену без оскорблений и унижения.",
    "self_harm": "ИИ отметил тему самоповреждения. Попробуйте безопасную сцену.",
    "input": ("Фото или описание не прошли проверку ИИ. Точная причина не указана. "
              "Попробуйте другое фото или измените описание."),
    "output": ("ИИ не смог выдать результат: он не прошёл проверку безопасности. "
               "Попробуйте описать другую сцену."),
}
_GENERIC = ("ИИ отклонил запрос, но не уточнил причину. "
            "Попробуйте другое фото или измените описание.")
VIDEO_BLOCKS = {
    f"{prefix}_{reason}" if reason else prefix: reason
    for prefix in ("content_blocked", "safety_blocked")
    for reason in (None, *_EXPLANATIONS)
}


def gemini_block(error):
    codes = {v.casefold() for v in (error.get("code"), error.get("status")) if isinstance(v, str)}
    if "content_blocked" in codes:
        return "content_blocked"
    if codes & {"safety", "prohibited_content", "blocklist", "jailbreak"}:
        return "safety_blocked"
    return None


def safe_reason(value):
    return value if isinstance(value, str) and value in _EXPLANATIONS else None


def explanation(reason):
    return _EXPLANATIONS.get(safe_reason(reason), _GENERIC)


def photo_refusal(reason):
    return explanation(reason) + "\n\nПопытка не списана."


# Do not infer the cause from a photo, the user's words or a brand name.
_CAUSES = {
    "minors": r"\b(?:images?|photos?|videos?|content) (?:of|with|depicting|containing|involving|contains?) "
              r"(?:(?:a |any )?(?:minors?|child(?:ren)?)\b|(?:people|persons?|individuals?|anyone) "
              r"under (?:the age of )?18\b)"
              r"|\b(?:изображени\w*|фото|видео) (?:с )?(?:несовершеннолетн\w*|детей|детьми|реб[её]нк\w*)"
              r"|\bлиц(?:а)?[,]? (?:не достигш\w*|младше) 18 лет\b",
    "characters": r"\bcopyright(?:ed|[- ]protected) characters?\b|персонаж\w*,? защищ[её]нн\w* авторским правом",
    "copyright": r"\bcopyright(?:ed (?:content|material|images?|music)| (?:restrictions?|infringement|policy))\b"
                 r"|(?:из-за|нарушени\w*) (?:ограничений )?авторск\w+ прав",
    "public_figures": r"\b(?:images?|photos?|depictions?) of public figures?\b",
}
# A topic mentioned in an example, a quoted prompt or a suggested alternative
# is not a reason. Require a direct link between the denial and its object.
_DENIAL = re.compile(
    r"(?:\b(?:input |request |content )?(?:blocked|rejected|refused)\s*:\s*"
    r"|\b(?:blocked|rejected|refused) (?:due to|because of|for) "
    r"|\b(?:i |we )?(?:can't|can’t|cannot|do not support|unable to) "
    r"(?:(?:generate|create|process|use|edit|animate|work with|include) )?"
    r"|\b(?:не могу|нельзя) (?:обрабатывать|создавать|использовать|анимировать) "
    r"|\b(?:отклон[её]н|заблокирован)\s*:\s*)$"
)
_PROHIBITED = re.compile(r"^\s+(?:(?:are|is) (?:not (?:allowed|supported|permitted)|prohibited|blocked)"
                         r"|не поддерживаются|запрещены)\b")


def refusal_reason(error, prompt):
    """Call only for a confirmed refusal; never return provider prose or arbitrary codes."""
    moderation = error.get("moderation_details")
    if isinstance(moderation, dict):
        categories = moderation.get("categories")
        if isinstance(categories, list) and len(categories) == 1 and isinstance(categories[0], str):
            category = categories[0].replace("-", "_")
            if category in {"violence", "sexual", "harassment", "self_harm"}:
                return category
        if moderation.get("moderation_stage") == "output":
            return "output"
    messages = [error.get("message")]
    details = error.get("details")
    if isinstance(details, list):
        for item in details[:8]:
            if isinstance(item, dict):
                messages.extend((item.get("message"), item.get("description")))
    causes = set()
    prompt_lines = [line.strip() for line in prompt.casefold().splitlines() if line.strip()]
    for message in messages:
        if not isinstance(message, str):
            continue
        text = message[:2048].casefold()
        for line in prompt_lines:
            text = text.replace(line, "…")
        text = re.sub(r'["«\x60][^"»\x60]*["»\x60]|https?://\S+|\S+@\S+', "…", text)
        if re.search(r"\b(?:may|might|possibly|perhaps|for example|not related|not due|not because|"
                     r"does not contain|not (?:blocked|rejected|refused|prohibited)|"
                     r"возможно|например|не связана|не из-за|не заблокирован)\b", text):
            continue
        for label, pattern in _CAUSES.items():
            for match in re.finditer(pattern, text):
                if _DENIAL.search(text[:match.start()]) or _PROHIBITED.match(text[match.end():]):
                    causes.add(label)
    if causes == {"characters", "copyright"}:
        return "characters"
    if len(causes) == 1:
        return causes.pop()
    if isinstance(moderation, dict) and moderation.get("moderation_stage") == "input":
        return "input"
    return None
