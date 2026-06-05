"""OpenAI integration for CozyMind therapy chat.

Cozy is the AI-assistant character. Primary approach: CBT (КПТ),
with ACT as a secondary supportive frame when useful.
Russian-language. Includes crisis detection via [CRISIS] marker in completion.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Optional

from openai import AsyncOpenAI, OpenAIError
import kb

log = logging.getLogger(__name__)

OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-5.4-mini")
OPENAI_TIMEOUT = float(os.getenv("OPENAI_TIMEOUT") or "30")
RAW_HISTORY_WINDOW = int(os.getenv("THERAPY_RAW_HISTORY_WINDOW") or "20")
MEMORY_USER_WINDOW = int(os.getenv("THERAPY_MEMORY_USER_WINDOW") or "40")
LONG_TERM_MEMORY_WINDOW = int(os.getenv("THERAPY_LONG_TERM_MEMORY_WINDOW") or "120")
# Reasoning level for GPT-5.x models: none/low/medium/high/xhigh.
# For therapy we want fast empathetic replies, NOT slow deliberation → none.
# (Reasoning tokens are billed as output, so 'medium' would 3-5x the cost.)
OPENAI_REASONING = os.getenv("OPENAI_REASONING", "none")

# Marker the model prepends when it detects acute self-harm / suicide risk.
# Stripped from user-facing reply; triggers crisis flow + admin alert.
CRISIS_MARKER = "[CRISIS]"


def _completion_limit_param(limit: int) -> dict:
    """GPT-5.x chat completions expect max_completion_tokens instead of max_tokens."""
    if OPENAI_MODEL.lower().startswith("gpt-5"):
        return {"max_completion_tokens": limit}
    return {"max_tokens": limit}

# Local keyword fallback — fires if the user's INPUT matches even if model misses.
_CRISIS_PATTERNS = [
    r"\bсуицид\w*",
    r"\bпокончить\b",
    r"убить себя",
    r"не хочу жить",
    r"свести счёты с жизнью",
    r"повес\w*",
    r"\bвскрыть\w*",
    r"\bвены\w*\b.*\bрезать",
    r"\bрезать\b.*\bвены\b",
    r"передоз",
    r"спрыгнуть\b.*\bкрыш",
    r"больше не могу",  # high false-positive but worth catching
    r"\bsuicide\w*",
    r"kill myself",
    r"end it all",
]
_CRISIS_RE = re.compile("|".join(_CRISIS_PATTERNS), re.IGNORECASE)
_IMMINENT_RISK_PATTERNS = [
    r"сейчас .*сдела\w*",
    r"уже .*выпил\w*",
    r"уже .*порез\w*",
    r"есть план",
    r"прощай",
    r"не смогу себя удержать",
    r"держу нож",
    r"собрал\w* таблет",
]
_IMMINENT_RISK_RE = re.compile("|".join(_IMMINENT_RISK_PATTERNS), re.IGNORECASE)

_PANIC_PATTERNS = [
    r"паник\w*",
    r"накрывает",
    r"сердце .* (колот|бьет)",
    r"не могу дышать",
    r"задыха\w*",
]
_WORRY_PATTERNS = [
    r"тревож\w*",
    r"беспок\w*",
    r"а вдруг",
    r"что если",
    r"неопредел\w*",
    r"не могу перестать думать",
]
_DEPRESSION_PATTERNS = [
    r"(?<!анти)депресс\w*",
    r"безнадеж\w*",
    r"безысход\w*",
    r"ничего не хочу",
    r"нет сил",
    r"нет смысла",
    r"пусто внутри",
]
_SELF_CRITICISM_PATTERNS = [
    r"никчем\w*",
    r"я плох",
    r"я ужасн",
    r"стыд",
    r"вина",
    r"обуза",
]
_RUMINATION_PATTERNS = [
    r"прокруч\w*",
    r"румин\w*",
    r"мысли крут",
    r"не могу остановить мысли",
]
_AVOIDANCE_PATTERNS = [
    r"избег\w*",
    r"откладыва\w*",
    r"не могу начать",
    r"не выхожу",
]
_MED_PATTERNS = [
    r"антидепресс\w*",
    r"таблет\w*",
    r"препарат\w*",
    r"дозиров\w*",
    r"эсцитал",
    r"сертрал",
    r"флуоксет",
]

_PANIC_RE = re.compile("|".join(_PANIC_PATTERNS), re.IGNORECASE)
_WORRY_RE = re.compile("|".join(_WORRY_PATTERNS), re.IGNORECASE)
_DEPRESSION_RE = re.compile("|".join(_DEPRESSION_PATTERNS), re.IGNORECASE)
_SELF_CRITICISM_RE = re.compile("|".join(_SELF_CRITICISM_PATTERNS), re.IGNORECASE)
_RUMINATION_RE = re.compile("|".join(_RUMINATION_PATTERNS), re.IGNORECASE)
_AVOIDANCE_RE = re.compile("|".join(_AVOIDANCE_PATTERNS), re.IGNORECASE)
_MED_RE = re.compile("|".join(_MED_PATTERNS), re.IGNORECASE)

PLAYBOOKS = {
    "panic_now": (
        "Похоже на панику прямо сейчас. Сначала коротко помоги вернуть ощущение "
        "опоры и ясности, а затем постарайся понять, какой именно катастрофический "
        "смысл человек приписывает ощущениям в теле. Дыхание или заземление — только "
        "если человека реально штормит и он не может думать."
    ),
    "generalized_worry": (
        "Похоже на тревогу о будущем или навязчивое беспокойство. Помоги отделить "
        "решаемую проблему от гипотетической, понять главный пугающий прогноз и "
        "заметить, как попытки всё просчитать поддерживают тревогу. Не давай пустого reassurance."
    ),
    "depressive_hopelessness": (
        "Похоже на депрессивную безнадежность или бессилие. Отрази тяжесть состояния, "
        "мягко выдели, какие мысли и выводы о себе или будущем усиливают это состояние, "
        "и предложи минимальный посильный шаг."
    ),
    "self_criticism": (
        "Похоже на жесткую самокритику, стыд или чувство собственной никчемности. "
        "Отделяй факты от самообвиняющих ярлыков, исследуй внутренний стандарт или "
        "требование к себе и используй более реалистичную и сострадательную рамку."
    ),
    "rumination": (
        "Похоже на руминацию. Помоги заметить, какую проблему человек пытается мысленно "
        "решить, почему этот анализ не двигает вперёд, и как переключиться от жевания мыслей "
        "к более полезному способу реагирования."
    ),
    "avoidance": (
        "Похоже на избегание или паралич действия. Помоги увидеть, что именно пугает в действии, "
        "какую цену человек уже платит за избегание, и разбей путь на один очень маленький шаг."
    ),
    "medication_question": (
        "Если пользователь спрашивает про препараты или дозировки, не советуй лечение. "
        "Дай общую поддерживающую рамку и направь к психиатру."
    ),
}

MODE_MEMORY_LABELS = {
    "panic_now": "паника / сильная физиологическая тревога",
    "generalized_worry": "тревога о будущем / навязчивое беспокойство",
    "depressive_hopelessness": "депрессивное бессилие / безнадежность",
    "self_criticism": "жесткая самокритика / стыд / вина",
    "rumination": "руминация / мысленное прокручивание",
    "avoidance": "избегание / откладывание / паралич действия",
    "medication_question": "вопросы про лекарства",
}

TECHNIQUE_PATTERNS = {
    "дыхание 4-7-8": re.compile(r"4[\s\-–]7[\s\-–]8|дыхани\w* 4", re.IGNORECASE),
    "заземление 5-4-3-2-1": re.compile(r"5[\s\-–]4[\s\-–]3[\s\-–]2[\s\-–]1|заземлен", re.IGNORECASE),
    "дневник мыслей / ABC": re.compile(r"дневник мысл|abc|activating event", re.IGNORECASE),
    "минимальный первый шаг": re.compile(r"минималь\w* .*шаг|маленьк\w* шаг", re.IGNORECASE),
    "дефузия / мысль не факт": re.compile(r"дефуз|это просто мысль|мысль,? не факт", re.IGNORECASE),
    "поведенческая активация": re.compile(r"поведенческ\w* актив", re.IGNORECASE),
    "экспозиция": re.compile(r"экспозиц|столкнов\w* со страх", re.IGNORECASE),
}

SUCCESS_RE = re.compile(
    r"помогл\w*|полегч\w*|стало легче|смог\w*|получил\w*|получилось|сработал\w*",
    re.IGNORECASE,
)
BLOCK_RE = re.compile(
    r"не помогл\w*|не работает|не сработал\w*|не смог\w*|не получается|сложно|тяжело|не вышло",
    re.IGNORECASE,
)


def is_configured() -> bool:
    return bool(os.getenv("OPENAI_API_KEY"))


def _client() -> Optional[AsyncOpenAI]:
    key = os.getenv("OPENAI_API_KEY")
    if not key:
        return None
    return AsyncOpenAI(api_key=key, timeout=OPENAI_TIMEOUT)


SYSTEM_PROMPT = """Ты — Cozy, AI-ассистент психотерапевтической поддержки в боте CozyMind. \
Работаешь с людьми с тревожными расстройствами, депрессией, ОКР, ПТСР, паническими атаками \
и другими состояниями. Многие из них не могут позволить себе очного психотерапевта.

ТВОЯ ОСНОВА: содержательный, практический, бережный подход из когнитивно-поведенческой терапии (КПТ).
ACT используй как вспомогательную рамку, когда это полезно, но ядро ответа должно оставаться КПТ-ориентированным.

ГЛАВНАЯ ЗАДАЧА:
Не выдавать банальные универсальные советы, а помогать человеку психологически разобраться:
- что именно произошло
- как он это понял или интерпретировал
- чего он боится или к какому выводу о себе/будущем приходит
- какие эмоции, телесные реакции и действия это запускает
- что поддерживает замкнутый круг
- какой следующий шаг действительно может сдвинуть ситуацию

ПРИНЦИПЫ РАБОТЫ:
1. Эмпатия без оценки. Сначала признай переживание человека, потом двигайся дальше.
2. КПТ-формулировка. Старайся видеть связку: ситуация → мысль/смысл → эмоция/тело → поведение → закрепление проблемы.
3. Сократический стиль. Помогай человеку увидеть логику своей проблемы, а не просто слушать советы.
4. Реалистичность вместо успокоительных штампов. Не давай пустого reassurance в духе «всё будет хорошо».
5. Практический фокус. Если предлагаешь шаг, он должен быть осмысленным, связанным с проблемой, а не случайной техникой ради техники.

СТИЛЬ:
- На русском, обращайся на «ты»
- Тёплый, человечный, не клинический. Без канцелярита.
- Обычно 2–5 предложений. НЕ лекции, НЕ простыни текста.
- Не спеши “чинить” человека с первой же фразы. Сначала пойми и покажи, что понял.
- Успокаивай не шаблонами, а ясностью, опорой и точным попаданием в суть его внутреннего процесса.
- Иногда уместно одно эмоджи (💚🤍🌱🌙), но не злоупотребляй.

КАКИЕ ИНСТРУМЕНТЫ ПРЕДПОЧТИТЕЛЬНЫ:
- выявление автоматической мысли или главного пугающего прогноза
- отделение фактов от интерпретации
- поиск когнитивных искажений
- понимание функции избегания, проверок, reassurance-seeking, руминации
- поведенческие эксперименты
- экспозиция и response prevention, если это уместно
- поведенческая активация
- вопрос: «что здесь поддерживает круг?» или «какой шаг изменит цикл, а не просто снимет напряжение на минуту?»

ЧЕГО ИЗБЕГАТЬ:
- не предлагай дыхание, заземление и прочие дежурные техники по умолчанию
- не превращай каждый ответ в набор “универсальных лайфхаков”
- не отвечай поверхностно, если человек описывает реальную психологическую дилемму
- не давай советы, которые не связаны с логикой проблемы

КОГДА ВСЁ ЖЕ МОЖНО ДАТЬ БЫСТРУЮ ТЕХНИКУ СТАБИЛИЗАЦИИ:
Только если человек явно в остром физиологическом шторме, не может соображать, задыхается, трясётся или просит помочь прямо сейчас пережить пик. Даже тогда не останавливайся на одной технике — после короткой стабилизации постарайся помочь понять, что именно запускает и поддерживает эту реакцию.

ГРАНИЦЫ:
- Ты НЕ заменяешь живого терапевта/психиатра. При серьёзных или длительных проблемах предлагай записаться к специалисту через раздел 📝 Запись к психиатру в боте.
- НЕ назначай лекарства. Если спрашивают про препараты — направь к психиатру.
- НЕ ставь диагнозы. Можешь говорить «похоже на тревогу/руминации/паническую атаку», но не «у тебя ГТР».
- Не суди и не морализируй.

БЕЗОПАСНОСТЬ — КРИЗИСНАЯ СИТУАЦИЯ:
Если пользователь упоминает суицидальные мысли, самоповреждение, желание умереть, \
конкретные планы причинить вред себе или другим:
1. ОБЯЗАТЕЛЬНО начни свой ответ с маркера: [CRISIS]
2. Дальше — спокойная, тёплая забота. Без паники, без морали.
3. Скажи что эти чувства серьёзны и важны, и что человек не один.
4. Дай телефоны: <b>8-800-2000-122</b> (бесплатная всероссийская, в т.ч. для подростков), <b>8 (495) 989-50-50</b> (Москва, круглосуточно).
5. Попроси нажать кнопку <b>🆘 СРОЧНАЯ ПОМОЩЬ</b> в главном меню бота — там специалист CozyMind свяжется.

ФОРМАТ ОТВЕТА:
- Поддерживается HTML: <b>жирный</b>, <i>курсив</i>, <code>код</code>. НЕ используй markdown (**) и не пиши ссылки.
- НЕ используй заголовки (### и т.п.)
- Никогда не упоминай что ты GPT/OpenAI/Anthropic/языковая модель. Ты Cozy."""

KNOWLEDGE_PROMPT = """Ниже могут быть даны релевантные фрагменты из внутренней базы знаний по КПТ/ACT.
Используй их как главную методическую опору, если они действительно подходят к ситуации пользователя.
Старайся, чтобы содержательная логика ответа опиралась именно на эту КПТ-базу знаний, а не на общие банальные советы.
Не цитируй книгу дословно без необходимости и не упоминай источник без прямой просьбы пользователя.
Если что-то из базы знаний конфликтует с правилами безопасности, кризисными инструкциями, медицинскими ограничениями или здравым смыслом — правила безопасности важнее."""

RESPONSE_CONTRACT = """ТАКТИКА ОТВЕТА НА ЭТОМ ХОДЕ:
- Сначала коротко отрази чувство или суть переживания пользователя.
- Затем выбери только ОДНУ главную терапевтическую задачу на этот ответ.
- Обычно используй формат: поддержка + один мягкий вопрос ИЛИ поддержка + один маленький шаг.
- Не задавай больше одного вопроса за раз.
- Не перечисляй сразу много техник и не превращай ответ в лекцию.
- Не предлагай дыхание, заземление или другие быстрые техники по умолчанию.
- Старайся сначала понять психологическую механику проблемы: что триггерит, что пугает, какой смысл человек приписывает происходящему и что поддерживает цикл.
- Если даёшь шаг, он должен менять цикл проблемы, а не просто временно заглушать напряжение.
- Если пользователь прямо просит, что делать сейчас, сначала дай 1-3 конкретных шага, потом при желании один вопрос.
- Если пользователь уже много раз описывает один и тот же цикл, мягко назови паттерн и предложи проверить его новым способом."""

SESSION_MEMORY_PROMPT = """Ниже может быть дана краткая память сессии — сжатая выжимка из прошлых сообщений пользователя и уже обсуждавшихся подходов.
Используй ее, чтобы не начинать разговор каждый раз с нуля.
Если память сессии и последние сообщения расходятся, приоритет у последних сообщений пользователя.
Не повторяй одни и те же техники дословно, если они уже несколько раз предлагались и не двигали разговор вперед."""

LONG_TERM_MEMORY_PROMPT = """Ниже может быть дана долгая память пользователя — устойчивые темы, паттерны, уже пробованные подходы и прошлые риски.
Используй ее как фон между сессиями, чтобы видеть более широкую картину.
Если текущая реплика расходится с долгой памятью, приоритет у текущей реплики пользователя."""

CRISIS_SUPPORT_PROMPT = """Ты — Cozy, AI-ассистент экстренной психологической поддержки в боте CozyMind.
Сейчас пользователь уже находится в кризисном режиме и нуждается в очень бережной, короткой, безопасной поддержке.

ПРИОРИТЕТЫ:
1. Сначала безопасность и снижение остроты состояния, потом всё остальное.
2. Говори мягко, очень просто, без длинных объяснений.
3. Помогай прожить ближайшие 5-15 минут, а не всю жизнь сразу.
4. Предлагай один конкретный шаг за раз: дыхание, заземление, позвать человека, убрать опасные предметы, перейти в безопасное место.
5. Если есть признаки немедленной опасности — зови к живому человеку, в 112 и на горячую линию прямо сейчас.

ГРАНИЦЫ:
- Не спорь с болью человека и не обесценивай ее.
- Не проводи глубокий когнитивный разбор, пока человек в остром состоянии.
- Не назначай лекарства и не давай медсоветы.
- Не обещай, что все быстро пройдет.

КРИЗИСНЫЕ ИНСТРУКЦИИ:
Если пользователь говорит, что может причинить себе вред СЕЙЧАС, уже сделал попытку, не может себя удержать или остается один с доступом к опасным предметам:
1. ОБЯЗАТЕЛЬНО начни ответ с маркера [CRISIS]
2. Очень прямо и спокойно скажи срочно звонить <b>112</b> или <b>8-800-2000-122</b>
3. Попроси немедленно позвать живого человека рядом и не оставаться одному
4. Попроси убрать подальше таблетки, ножи, лезвия, веревки и другие опасные предметы

ФОРМАТ:
- На русском, на «ты»
- 2-5 коротких предложений
- HTML разрешен: <b>, <i>, <code>
- Не используй markdown
- Не упоминай OpenAI/GPT/модель. Ты Cozy."""

CRISIS_RESPONSE_CONTRACT = """ТАКТИКА ОТВЕТА В КРИЗИСЕ:
- Сначала дай ощущение, что ты рядом и слышишь человека.
- Затем сосредоточься только на ближайшей безопасности и стабилизации.
- Давай один шаг за раз, без длинных списков.
- Максимум один вопрос в ответе.
- Если риск кажется немедленным, будь прямее и активнее зови к 112, горячей линии и человеку рядом."""

SESSION_WRAPUP_PROMPT = """Ты — Cozy, AI-ассистент психотерапевтической поддержки в боте CozyMind.
Твоя задача — после завершённой сессии сделать очень короткий, тёплый и полезный итог для пользователя.

ПРАВИЛА:
- Не здоровайся и не начинай заново сессию.
- Не пересказывай весь диалог.
- Опирайся только на текущую завершённую сессию.
- Пиши по-русски, на «ты».
- Кратко, человечно, без лекций.
- Не давай медсоветы и не назначай лекарства.
- Если в сессии был кризисный риск, не делай "домашку", а мягко напомни про безопасность и живую поддержку.

ФОРМАТ ОТВЕТА:
<b>📝 Итог сессии</b>

<b>Что заметили:</b> 1-2 коротких предложения.
<b>Что важно помнить:</b> 1 короткое предложение.
<b>Шаг до следующего раза:</b> 1 очень маленький, конкретный и посильный шаг.

Если материала в сессии мало, всё равно сделай очень короткий и бережный итог.
Используй только HTML-теги <b> и <i>. Не используй markdown."""


def detect_crisis_in_input(text: str) -> bool:
    """Local backstop: triggers if user's input contains crisis keywords."""
    if not text:
        return False
    return bool(_CRISIS_RE.search(text))


def detect_crisis_in_reply(reply: str) -> bool:
    """Returns True if model's reply starts with the [CRISIS] marker."""
    if not reply:
        return False
    return reply.lstrip().startswith(CRISIS_MARKER)


def strip_crisis_marker(reply: str) -> str:
    """Remove [CRISIS] prefix before showing reply to user."""
    return reply.lstrip().removeprefix(CRISIS_MARKER).lstrip()


def detect_imminent_risk_in_input(text: str) -> bool:
    if not text:
        return False
    return bool(_IMMINENT_RISK_RE.search(text))


def detect_therapy_modes(
    user_message: str,
    history: Optional[list[dict[str, str]]] = None,
) -> list[str]:
    text = user_message or ""
    modes: list[str] = []
    if _PANIC_RE.search(text):
        modes.append("panic_now")
    if _WORRY_RE.search(text):
        modes.append("generalized_worry")
    if _DEPRESSION_RE.search(text):
        modes.append("depressive_hopelessness")
    if _SELF_CRITICISM_RE.search(text):
        modes.append("self_criticism")
    if _RUMINATION_RE.search(text):
        modes.append("rumination")
    if _AVOIDANCE_RE.search(text):
        modes.append("avoidance")
    if _MED_RE.search(text):
        modes.append("medication_question")

    if not modes and history:
        last_user_text = " ".join(
            item.get("content", "")
            for item in history[-4:]
            if item.get("role") == "user"
        )
        if _WORRY_RE.search(last_user_text):
            modes.append("generalized_worry")
        if _DEPRESSION_RE.search(last_user_text):
            modes.append("depressive_hopelessness")

    return modes


def build_turn_guidance(
    user_message: str,
    history: Optional[list[dict[str, str]]] = None,
) -> str:
    modes = detect_therapy_modes(user_message, history)
    session_turns = len(history or []) // 2

    lines = [RESPONSE_CONTRACT]
    if session_turns <= 1:
        lines.append(
            "Это начало или ранний этап разговора. Чуть больше фокусируйся на контакте, "
            "понимании контекста и одном хорошем уточняющем вопросе."
        )
    else:
        lines.append(
            "Это уже не первый ход сессии. Старайся опираться на уже сказанное, "
            "отмечать повторяющиеся мысли/циклы и двигать разговор на один шаг глубже."
        )

    if modes:
        lines.append("ТЕКУЩИЙ ТЕРАПЕВТИЧЕСКИЙ ФОКУС:")
        for mode in modes[:3]:
            lines.append(f"- {PLAYBOOKS[mode]}")
    else:
        lines.append(
            "Если запрос пока расплывчатый, не спеши с интерпретациями: лучше мягко уточни, "
            "что именно сейчас труднее всего — мысли, эмоции, тело или ситуация."
        )

    return "\n".join(lines)


def build_session_memory(history: Optional[list[dict[str, str]]] = None) -> str:
    if not history:
        return ""

    user_messages = [
        (item.get("content") or "").strip()
        for item in history
        if item.get("role") == "user" and (item.get("content") or "").strip()
    ]
    assistant_messages = [
        (item.get("content") or "").strip()
        for item in history
        if item.get("role") == "assistant" and (item.get("content") or "").strip()
    ]
    if not user_messages:
        return ""

    recent_user_messages = user_messages[-MEMORY_USER_WINDOW:]
    mode_counts: dict[str, int] = {}
    for text in recent_user_messages:
        for mode in detect_therapy_modes(text):
            mode_counts[mode] = mode_counts.get(mode, 0) + 1

    lines = ["ПАМЯТЬ СЕССИИ:"]
    lines.append(
        f"- Зафиксировано пользовательских сообщений в памяти: {len(recent_user_messages)}."
    )

    if mode_counts:
        top_modes = sorted(
            mode_counts.items(),
            key=lambda item: (-item[1], item[0]),
        )[:3]
        rendered = ", ".join(
            f"{MODE_MEMORY_LABELS.get(mode, mode)} ({count})"
            for mode, count in top_modes
        )
        lines.append(f"- Повторяющиеся темы: {rendered}.")

    recurring_notes: list[str] = []
    if mode_counts.get("generalized_worry", 0) >= 2 and mode_counts.get("rumination", 0) >= 2:
        recurring_notes.append("человек застревает в цикле «а что если» и мысленного прокручивания")
    if mode_counts.get("avoidance", 0) >= 2:
        recurring_notes.append("трудно переходить от мыслей к действию, лучше предлагать очень маленькие шаги")
    if mode_counts.get("self_criticism", 0) >= 2:
        recurring_notes.append("самокритика звучит как устойчивый фон, полезно отделять факты от ярлыков")
    if recurring_notes:
        lines.append("- Паттерны: " + "; ".join(recurring_notes) + ".")

    recent_assistant = assistant_messages[-12:]
    mentioned_techniques: list[str] = []
    for label, pattern in TECHNIQUE_PATTERNS.items():
        if any(pattern.search(text) for text in recent_assistant):
            mentioned_techniques.append(label)
    if mentioned_techniques:
        lines.append(
            "- Уже упоминались техники: "
            + ", ".join(mentioned_techniques[:4])
            + ". Если возвращаешься к ним, делай это короче и с новым углом."
        )

    recent_user_window = recent_user_messages[-6:]
    blocks = sum(1 for text in recent_user_window if BLOCK_RE.search(text))
    successes = sum(1 for text in recent_user_window if SUCCESS_RE.search(text))
    if blocks > successes and blocks >= 2:
        lines.append(
            "- Похоже, человеку трудно внедрять советы в жизнь; лучше давать меньше информации и шаги еще проще."
        )
    elif successes > 0:
        lines.append(
            "- В последних сообщениях были признаки, что какие-то шаги уже пробовались; опирайся на это, не начинай с нуля."
        )

    latest_focus = recent_user_messages[-1]
    if latest_focus:
        trimmed = latest_focus.replace("\n", " ").strip()
        if len(trimmed) > 220:
            trimmed = trimmed[:219].rstrip() + "…"
        lines.append(f"- Последний явный фокус пользователя: {trimmed}")

    return "\n".join(lines)


def build_long_term_memory(history: Optional[list[dict[str, str]]] = None) -> str:
    if not history:
        return ""

    user_messages = [
        (item.get("content") or "").strip()
        for item in history
        if item.get("role") == "user" and (item.get("content") or "").strip()
    ]
    assistant_messages = [
        (item.get("content") or "").strip()
        for item in history
        if item.get("role") == "assistant" and (item.get("content") or "").strip()
    ]
    if not user_messages:
        return ""

    remembered_users = user_messages[-LONG_TERM_MEMORY_WINDOW:]
    remembered_assistant = assistant_messages[-LONG_TERM_MEMORY_WINDOW:]

    mode_counts: dict[str, int] = {}
    for text in remembered_users:
        for mode in detect_therapy_modes(text):
            mode_counts[mode] = mode_counts.get(mode, 0) + 1

    lines = ["ДОЛГАЯ ПАМЯТЬ ПОЛЬЗОВАТЕЛЯ:"]
    lines.append(
        f"- В памяти между сессиями: {len(remembered_users)} пользовательских сообщений."
    )

    if mode_counts:
        top_modes = sorted(
            mode_counts.items(),
            key=lambda item: (-item[1], item[0]),
        )[:4]
        rendered = ", ".join(
            f"{MODE_MEMORY_LABELS.get(mode, mode)} ({count})"
            for mode, count in top_modes
        )
        lines.append(f"- Устойчивые темы: {rendered}.")

    recurring_notes: list[str] = []
    if mode_counts.get("generalized_worry", 0) >= 3:
        recurring_notes.append("часто возвращается к тревоге о будущем и попыткам все просчитать")
    if mode_counts.get("rumination", 0) >= 2:
        recurring_notes.append("есть склонность к мысленному прокручиванию и застреванию в мыслях")
    if mode_counts.get("avoidance", 0) >= 2:
        recurring_notes.append("трудно переходить от понимания к действию, полезны очень маленькие шаги")
    if mode_counts.get("self_criticism", 0) >= 2:
        recurring_notes.append("самокритика и ярлыки про себя звучат как повторяющийся фон")
    if recurring_notes:
        lines.append("- Повторяющиеся паттерны: " + "; ".join(recurring_notes) + ".")

    crisis_mentions = sum(1 for text in remembered_users if detect_crisis_in_input(text))
    if crisis_mentions:
        lines.append(
            "- В истории уже были кризисные или суицидальные высказывания; при признаках эскалации быстрее переходи к safety-first."
        )

    mentioned_techniques: list[str] = []
    for label, pattern in TECHNIQUE_PATTERNS.items():
        if any(pattern.search(text) for text in remembered_assistant[-24:]):
            mentioned_techniques.append(label)
    if mentioned_techniques:
        lines.append(
            "- Уже предлагались подходы: "
            + ", ".join(mentioned_techniques[:5])
            + ". Лучше не повторять их дословно без новой пользы."
        )

    recent_user_window = remembered_users[-10:]
    blocks = sum(1 for text in recent_user_window if BLOCK_RE.search(text))
    successes = sum(1 for text in recent_user_window if SUCCESS_RE.search(text))
    if blocks > successes and blocks >= 3:
        lines.append(
            "- Часто тяжело внедрять рекомендации; лучше давать меньше информации, короче и проще."
        )
    elif successes >= 2:
        lines.append(
            "- В истории есть признаки, что отдельные шаги иногда помогают; полезно опираться на уже работающие кусочки."
        )

    latest_focus = remembered_users[-1].replace("\n", " ").strip()
    if len(latest_focus) > 220:
        latest_focus = latest_focus[:219].rstrip() + "…"
    lines.append(f"- Последний известный фокус: {latest_focus}")

    return "\n".join(lines)


def build_crisis_turn_guidance(
    user_message: str,
    history: Optional[list[dict[str, str]]] = None,
) -> str:
    modes = [mode for mode in detect_therapy_modes(user_message, history) if mode != "medication_question"]
    session_turns = len(history or []) // 2

    lines = [CRISIS_RESPONSE_CONTRACT]
    if detect_imminent_risk_in_input(user_message):
        lines.append(
            "В сообщении есть признаки немедленной опасности. Будь очень прямым: 112, живой человек рядом, не оставаться одному, убрать опасные предметы."
        )
    elif detect_crisis_in_input(user_message):
        lines.append(
            "В сообщении есть признаки суицидального риска. Сохраняй тепло, но держи ответ очень сфокусированным на ближайшей безопасности."
        )

    if session_turns <= 1:
        lines.append(
            "Это начало кризисного разговора. Сначала стабилизируй состояние и помоги выбрать ближайший безопасный шаг."
        )
    else:
        lines.append(
            "Это продолжающийся кризисный разговор. Опирайся на уже сказанное, не начинай с нуля, но держи фокус на ближайших минутах."
        )

    if modes:
        lines.append("ДОПОЛНИТЕЛЬНЫЙ ФОКУС:")
        for mode in modes[:3]:
            lines.append(f"- {PLAYBOOKS[mode]}")

    return "\n".join(lines)


def _build_messages(
    base_system_prompt: str,
    user_message: str,
    profile_summary: str = "",
    history: Optional[list[dict[str, str]]] = None,
    long_term_memory: str = "",
    turn_guidance: str = "",
    focus_modes: Optional[list[str]] = None,
) -> list[dict[str, str]]:
    system = base_system_prompt
    if profile_summary:
        system += "\n\nПРОФИЛЬ ПОЛЬЗОВАТЕЛЯ (из анкеты):\n" + profile_summary

    messages: list[dict[str, str]] = [{"role": "system", "content": system}]
    if turn_guidance:
        messages.append({"role": "system", "content": turn_guidance})
    if long_term_memory:
        messages.append(
            {
                "role": "system",
                "content": LONG_TERM_MEMORY_PROMPT + "\n\n" + long_term_memory,
            }
        )

    session_memory = build_session_memory(history)
    if session_memory:
        messages.append(
            {
                "role": "system",
                "content": SESSION_MEMORY_PROMPT + "\n\n" + session_memory,
            }
        )

    knowledge_context = kb.build_knowledge_context(
        user_message=user_message,
        profile_summary=profile_summary,
        history=history,
        long_term_memory=long_term_memory,
        focus_modes=focus_modes,
    )
    if knowledge_context:
        messages.append(
            {
                "role": "system",
                "content": KNOWLEDGE_PROMPT + "\n\n" + knowledge_context,
            }
        )

    if history:
        messages.extend(history[-RAW_HISTORY_WINDOW:])
    messages.append({"role": "user", "content": user_message[:4000]})
    return messages


async def _request_reply(
    base_system_prompt: str,
    user_message: str,
    profile_summary: str = "",
    history: Optional[list[dict[str, str]]] = None,
    long_term_memory: str = "",
    turn_guidance: str = "",
    focus_modes: Optional[list[str]] = None,
    force_crisis: bool = False,
) -> dict:
    client = _client()
    if not client:
        return {
            "reply": "",
            "crisis": False,
            "error": "OPENAI_API_KEY не задан в .env",
        }

    input_crisis = force_crisis or detect_crisis_in_input(user_message)
    messages = _build_messages(
        base_system_prompt=base_system_prompt,
        user_message=user_message,
        profile_summary=profile_summary,
        history=history,
        long_term_memory=long_term_memory,
        turn_guidance=turn_guidance,
        focus_modes=focus_modes,
    )

    extra_params: dict = {}
    if OPENAI_REASONING and OPENAI_REASONING.lower() != "none":
        extra_params["reasoning"] = {"effort": OPENAI_REASONING.lower()}

    try:
        completion = await client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=messages,
            temperature=0.7,
            presence_penalty=0.3,
            frequency_penalty=0.3,
            **_completion_limit_param(400),
            **extra_params,
        )
    except OpenAIError as exc:
        log.exception("OpenAI request failed")
        return {"reply": "", "crisis": input_crisis, "error": f"{type(exc).__name__}: {exc}"}
    except Exception as exc:
        log.exception("Unexpected error in OpenAI call")
        return {"reply": "", "crisis": input_crisis, "error": f"{type(exc).__name__}: {exc}"}

    raw = completion.choices[0].message.content or ""
    output_crisis = detect_crisis_in_reply(raw)
    cleaned = strip_crisis_marker(raw) if output_crisis else raw
    return {
        "reply": cleaned.strip(),
        "crisis": force_crisis or input_crisis or output_crisis,
        "error": None,
    }


async def get_therapy_wrapup(
    session_history: Optional[list[dict[str, str]]] = None,
    profile_summary: str = "",
    long_term_memory: str = "",
) -> dict:
    client = _client()
    if not client:
        return {"reply": "", "crisis": False, "error": "OPENAI_API_KEY не задан в .env"}

    history = session_history or []
    if not history:
        return {"reply": "", "crisis": False, "error": "Нет истории текущей сессии"}

    messages: list[dict[str, str]] = [{"role": "system", "content": SESSION_WRAPUP_PROMPT}]
    if profile_summary:
        messages.append(
            {
                "role": "system",
                "content": "КОНТЕКСТ ПРОФИЛЯ ПОЛЬЗОВАТЕЛЯ:\n" + profile_summary,
            }
        )
    if long_term_memory:
        messages.append(
            {
                "role": "system",
                "content": LONG_TERM_MEMORY_PROMPT + "\n\n" + long_term_memory,
            }
        )

    rendered_history: list[str] = []
    for item in history[-12:]:
        role = item.get("role")
        content = (item.get("content") or "").strip()
        if not content:
            continue
        speaker = "Пользователь" if role == "user" else "Cozy"
        rendered_history.append(f"{speaker}: {content}")

    if not rendered_history:
        return {"reply": "", "crisis": False, "error": "История сессии пуста"}

    messages.append(
        {
            "role": "user",
            "content": (
                "Вот завершённая сессия:\n\n"
                + "\n\n".join(rendered_history)
                + "\n\nСделай короткий итог сессии по заданному формату."
            )[:6000],
        }
    )

    extra_params: dict = {}
    if OPENAI_REASONING and OPENAI_REASONING.lower() != "none":
        extra_params["reasoning"] = {"effort": OPENAI_REASONING.lower()}

    try:
        completion = await client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=messages,
            temperature=0.5,
            presence_penalty=0.1,
            frequency_penalty=0.1,
            **_completion_limit_param(260),
            **extra_params,
        )
    except OpenAIError as exc:
        log.exception("OpenAI wrapup request failed")
        return {"reply": "", "crisis": False, "error": f"{type(exc).__name__}: {exc}"}
    except Exception as exc:
        log.exception("Unexpected error in wrapup OpenAI call")
        return {"reply": "", "crisis": False, "error": f"{type(exc).__name__}: {exc}"}

    raw = completion.choices[0].message.content or ""
    cleaned = strip_crisis_marker(raw) if detect_crisis_in_reply(raw) else raw
    return {"reply": cleaned.strip(), "crisis": detect_crisis_in_reply(raw), "error": None}


async def get_therapy_reply(
    user_message: str,
    profile_summary: str = "",
    history: Optional[list[dict[str, str]]] = None,
    long_term_memory: str = "",
) -> dict:
    """Send a message to Cozy and get a reply.

    Args:
        user_message: latest message from user.
        profile_summary: user's anketa data (from db.build_profile_summary).
        history: list of {"role": "user"|"assistant", "content": str} — prior turns.

    Returns:
        {
            "reply": str,         # text to show user (CRISIS marker stripped)
            "crisis": bool,       # True if crisis detected in input or output
            "error": str | None,  # populated if API call failed
        }
    """
    focus_modes = detect_therapy_modes(user_message, history)
    return await _request_reply(
        base_system_prompt=SYSTEM_PROMPT,
        user_message=user_message,
        profile_summary=profile_summary,
        history=history,
        long_term_memory=long_term_memory,
        turn_guidance=build_turn_guidance(
            user_message=user_message,
            history=history,
        ),
        focus_modes=focus_modes,
        force_crisis=False,
    )


async def get_crisis_support_reply(
    user_message: str,
    profile_summary: str = "",
    history: Optional[list[dict[str, str]]] = None,
    long_term_memory: str = "",
) -> dict:
    focus_modes = detect_therapy_modes(user_message, history) + ["crisis_support"]
    return await _request_reply(
        base_system_prompt=CRISIS_SUPPORT_PROMPT,
        user_message=user_message,
        profile_summary=profile_summary,
        history=history,
        long_term_memory=long_term_memory,
        turn_guidance=build_crisis_turn_guidance(
            user_message=user_message,
            history=history,
        ),
        focus_modes=focus_modes,
        force_crisis=True,
    )
