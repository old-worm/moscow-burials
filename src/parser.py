"""Чистые функции разбора шифров участков, надписей на памятниках и дат."""

from __future__ import annotations

import calendar
import datetime
import functools
import json
import math
import re
from typing import Any
import unicodedata

from src.models import ParsedPerson

DATE_TOKEN_RE = re.compile(
    r"^(?:\d{2}\.\d{2}\.\d{4}|год\s*[\d*]+|месяц\s+\d{2}|день\s+\d{2})$"
)
YEAR_TOKEN_RE = re.compile(r"^год\s*(\d{4})$")
FULL_DATE_RE = re.compile(r"^\d{2}\.\d{2}\.(\d{4})$")
# Слово ФИО; «*» в реестре заменяет нечитаемые буквы и входит в слово («р*даков»)
WORD_RE = re.compile(r"[а-яa-z0-9*]+(?:-[а-яa-z0-9*]+)*")
WHITESPACE_RE = re.compile(r"\s+")

COLUMBARIUM_PREFIXES = frozenset({"КО", "КСФ", "КЗ", "К"})

GRAVE_TYPE_TO_CODE: dict[str, int] = {
    "гробом в землю": 1,
    "1": 1,
    "урной в открытый колумбарий": 2,
    "2": 2,
    "урной в землю": 3,
    "3": 3,
}

GRAVE_TYPE_LABELS: dict[int, str] = {
    1: "гробом в землю",
    2: "урной в открытый колумбарий",
    3: "урной в землю",
}


SPACES_RE = re.compile(r" {2,}")
LATIN_LETTER_RE = re.compile(r"[A-Za-z]")
# Слово из букв любого алфавита (для поиска слов, где латиница смешана с кириллицей);
# «*» в реестре заменяет нечитаемую букву, поэтому «Ш*мсен*nар» — одно слово
LETTERS_WORD_RE = re.compile(r"[^\W\d_]+(?:\*+[^\W\d_]+)*")
# Буквы-двойники для слов, где смешаны латиница и кириллица (fix_mixed_script_words).
# Латинские -> кириллические: «Cергей», «Артeмов», «Василiй» (i вместо дореформенной
# «і»), «Jоаннъ» (J вместо «І»), «Ибраhим» (h вместо татарской и азербайджанской «һ»),
# «Симеwнович» (w вместо церковнославянской «ѡ»), «Марbя» (b вместо «ь»).
# Строчные t и m на кириллические не похожи, но внутри русского слова («Пеtров»,
# «Маmонтов») это те же Т и М, набранные латиницей: слова с латинским большинством
# («Tomas» с русской «о») по-прежнему переводятся в латиницу.
LATIN_LOOKALIKES = "aceopxykijhwbtmACEOPXYKIJBHMT"
LATIN_TO_CYRILLIC = str.maketrans(
    LATIN_LOOKALIKES,
    # і, і, һ, ѡ / І, І
    "асеорхук\u0456\u0456\u04bb\u0461ьтмАСЕОРХУК\u0406\u0406ВНМТ",
)
# Кириллические -> латинские, для иностранных слов с вкраплением кириллицы:
# «Koggе», «Walenсina», «Viгgilio» (русская «г» вместо r).
CYRILLIC_LOOKALIKES = "асеорхук\u0456гАВСЕНКМОРТХ\u0406"
CYRILLIC_TO_LATIN = str.maketrans(CYRILLIC_LOOKALIKES, "aceopxykirABCEHKMOPTXI")
# Отдельная латинская буква среди кириллицы — инициал или предлог («Строковская E М»,
# «Грязнов А. C.», «c женой»). I и J не трогаются (римские цифры: «МЗГИ -73 882 - I»),
# b, h, w — тоже: как отдельные буквы они не похожи на «ь», «һ», «ѡ».
# Звёздочки после буквы, за которыми без пробела идёт слово с заглавной («А***Алексеевна»,
# «Песель**Борис»): в поисковых полях после них ставится пробел. «Мач**кова», «МАЧ**КОВА»
# и звёздочки в начале слова («*Тополянская») слово не делят.
STAR_WORD_BREAK_RE = re.compile(
    r"(?<=[^\W\d_])(\*+)(?=[A-ZА-ЯЁІЇѢѲѴѠҺ][a-zа-яёіїѣѳѵѡһ])"
)
# Инициалы через звёздочки («В*В*», «А*П»): каждый — отдельное слово
# (заглавные буквы; «*и*а» — слово с пропусками, не инициалы)
STAR_INITIALS_RE = re.compile(
    r"(?<![\w*])(?:[A-ZА-ЯЁІЇѢѲѴѠҺ]\*+)+[A-ZА-ЯЁІЇѢѲѴѠҺ]\**(?![\w*])"
)
STAR_INITIAL_SPLIT_RE = re.compile(r"(?<=\*)(?=[^\W\d_])")
# В строке КАПСОМ инициалами считаются только буквы, за каждой из которых звёздочки
# («А*И*»); «К*А» — слово с пропуском, оно приводится к «К*а»
CAPS_STAR_INITIALS_RE = re.compile(r"(?:[A-ZА-ЯЁІЇѢѲѴѠҺ]\*+){2,}")
# Без опоры на регистр (запрос строчными или КАПСОМ): звёздочки между буквами, если
# дальше идут хотя бы две буквы, и инициалы из любых букв
STAR_WORD_BREAK_ANY_CASE_RE = re.compile(r"(?<=[^\W\d_])(\*+)(?=[^\W\d_]{2})")
STAR_INITIALS_ANY_CASE_RE = re.compile(
    r"(?<![\w*])(?:[^\W\d_]\*+)+[^\W\d_]\**(?![\w*])"
)


def split_star_words(text: str, any_case: bool = False, initials: bool = True) -> str:
    """Разделяет пробелом слова, слитые звёздочками (для поисковых полей и запроса).

    «А***Алексеевна» -> «А*** Алексеевна», «В*В*» -> «В* В*». Сам текст надписи
    не меняется: разделение нужно, чтобы находились отдельные слова.

    Args:
        text: ФИО или строка запроса.
        any_case: Делить без опоры на регистр («а***алексеевна»): запасной путь поиска,
            когда слово целиком в индексе не найдено.
        initials: Делить ли инициалы через звёздочки (в запросе это решается по индексу).

    Returns:
        Текст с пробелами между слитыми словами.
    """
    if "*" not in text:
        return text
    word_break, initials_re = (
        (STAR_WORD_BREAK_ANY_CASE_RE, STAR_INITIALS_ANY_CASE_RE)
        if any_case
        else (STAR_WORD_BREAK_RE, STAR_INITIALS_RE)
    )
    text = word_break.sub(r"\1 ", text)
    if not initials:
        return text
    return initials_re.sub(lambda m: STAR_INITIAL_SPLIT_RE.sub(" ", m.group(0)), text)
SINGLE_LATIN_LOOKALIKES = "aceopxykACEOPXYKBHMT"
SINGLE_LATIN_RE = re.compile(rf"(?<![\w*])[{SINGLE_LATIN_LOOKALIKES}](?![\w*])")
CYRILLIC_LETTER_RE = re.compile(r"[а-яёА-ЯЁ]")
# Для ключа сравнения надписей (inscription_compare_key): строчные латинские буквы,
# похожие на кириллические в каком-либо регистре (m, t, h, b — по заглавным M, T, H, B),
# и «һ», «ь» — то, во что исправляются строчные h, b («Ибраhимов» -> «Ибраһимов»),
# тогда как те же буквы капсом читаются как «Н», «В» («ИБРАHИМОВ» -> «Ибранимов»).
# j не входит: «Jan» и «Ian» — разные имена.
COMPARE_LATIN_TO_CYRILLIC = str.maketrans("aceopxykimthbһь", "асеорхукімтнвнв")
_COMPARE_RICHER = frozenset("һьҺЬ")
# Дореформенные и церковнославянские буквы, которые поиск приравнивает к современным:
# «і» и «ї» (церковнославянское начертание «і»), «ѵ» (ижица) -> «и», «ѣ» (ять) -> «е»,
# «ѳ» (фита) -> «ф», «ѡ» (омега) -> «о»; татарская и азербайджанская «һ» -> «х»
# («Маһмудов» — «Махмудов»). Регистр уже нижний.
PREREFORM_FOLD = str.maketrans("іїѵѣѳѡһ", "иииефох")
# Твёрдый знак на конце слова (дореформенное «Іоаннъ», «Родіоновъ»)
FINAL_HARD_SIGN_RE = re.compile(r"(?<=[а-я])ъ+(?![а-я])")
# Слово после свёртки однородно по алфавиту и дальше не меняется; смешанное слово
# может стать исправимым после одной свёртки, поэтому хватает нескольких проходов.
_FOLD_MAX_PASSES = 4


def _is_cyrillic(ch: str) -> bool:
    return "Ѐ" <= ch <= "ӿ"


def _is_latin(ch: str) -> bool:
    return "a" <= ch <= "z" or "A" <= ch <= "Z"


def _char_class(code_points: list[int]) -> str:
    """Собирает класс символов регулярного выражения из списка кодов (с диапазонами)."""
    parts: list[str] = []
    i = 0
    while i < len(code_points):
        j = i
        while j + 1 < len(code_points) and code_points[j + 1] == code_points[j] + 1:
            j += 1
        first, last = code_points[i], code_points[j]
        parts.append(f"\\U{first:08x}" if first == last else f"\\U{first:08x}-\\U{last:08x}")
        i = j + 1
    return "[" + "".join(parts) + "]"


@functools.lru_cache(maxsize=None)
def _cleanup_patterns() -> tuple[re.Pattern[str], re.Pattern[str]]:
    """Регулярные выражения для clean_text: (невидимые символы, пробелы кроме обычного).

    Строятся один раз перебором всех символов Unicode (~0,1 с), чтобы набор совпадал
    с версией Unicode встроенного Python и не требовал ручного списка.
    """
    invisible: list[int] = []
    spaces: list[int] = []
    for cp in range(0x110000):
        ch = chr(cp)
        if ch == " ":
            continue
        if ch.isspace() or cp == 0x200B:
            spaces.append(cp)
        elif unicodedata.category(ch) in ("Cf", "Cc"):
            invisible.append(cp)
    return re.compile(_char_class(invisible)), re.compile(_char_class(spaces))


def clean_text(text: str) -> str:
    """Убирает из текста невидимые символы и приводит пробелы к обычным одиночным.

    Удаляются символы форматирования Unicode (мягкий перенос, соединители нулевой
    ширины, BOM, метки направления текста) и управляющие символы. Любой пробельный
    символ (неразрывный пробел, узкий пробел, табуляция, перевод строки), а также
    пробел нулевой ширины U+200B, которым иногда разделяют слова, становится обычным
    пробелом; повторные пробелы схлопываются. Так в базу и в буфер обмена попадает
    текст, который выглядит и копируется одинаково.

    Args:
        text: Исходная строка (одна строка надписи или значение поля).

    Returns:
        Очищенная строка без пробелов по краям.
    """
    if not text:
        return ""
    invisible_re, spaces_re = _cleanup_patterns()
    if spaces_re.search(text):
        text = spaces_re.sub(" ", text)
    if invisible_re.search(text):
        text = invisible_re.sub("", text)
    if "  " in text:
        text = SPACES_RE.sub(" ", text)
    return text.strip()


def fix_mixed_script_words(text: str) -> str:
    """Исправляет слова, в которых смешаны латиница и кириллица, по буквам-двойникам.

    Если латинских букв больше и у всех кириллических букв есть латинские двойники,
    слово переводится в латиницу («Koggе» -> «Kogge», «Mеxico» -> «Mexico»). Иначе, если
    у всех латинских букв есть кириллические двойники, — в кириллицу («Cергей» ->
    «Сергей»). В остальных случаях («Пуzкова», «Pelaбha», «Ш*мсен*nар») слово не
    меняется: какая буква имелась в виду, не ясно.
    Слова целиком на одном алфавите не меняются, кроме отдельной латинской буквы
    в кириллической строке без латинских слов («Строковская E М» -> «Строковская Е М»).

    Args:
        text: Строка надписи.

    Returns:
        Строка с исправленными словами.
    """
    if text.isascii() or not LATIN_LETTER_RE.search(text):
        return text

    def fix(m: re.Match[str]) -> str:
        word = m.group(0)
        latin = [ch for ch in word if _is_latin(ch)]
        cyrillic = [ch for ch in word if _is_cyrillic(ch)]
        if not latin or not cyrillic:
            return word
        if len(latin) > len(cyrillic) and all(ch in CYRILLIC_LOOKALIKES for ch in cyrillic):
            return word.translate(CYRILLIC_TO_LATIN)
        if all(ch in LATIN_LOOKALIKES for ch in latin):
            return word.translate(LATIN_TO_CYRILLIC)
        return word

    fixed = LETTERS_WORD_RE.sub(fix, text)
    if SINGLE_LATIN_RE.search(fixed) and CYRILLIC_LETTER_RE.search(fixed):
        latin_words = (
            w for w in LETTERS_WORD_RE.findall(fixed) if sum(map(_is_latin, w)) > 1
        )
        if next(latin_words, None) is None:
            fixed = SINGLE_LATIN_RE.sub(lambda m: m.group(0).translate(LATIN_TO_CYRILLIC), fixed)
    return fixed


def clean_inscription_line(line: str) -> str:
    """Полная очистка строки надписи перед записью в базу.

    Невидимые символы и лишние пробелы (clean_text), латинские двойники в русских
    словах (fix_mixed_script_words), регистр ФИО (normalize_name_case).

    Args:
        line: Одна строка надписи.

    Returns:
        Очищенная строка (может быть пустой).
    """
    cleaned = clean_text(line)
    return _fix_lookalikes_and_case(cleaned) if cleaned else ""


def _fix_lookalikes_and_case(text: str) -> str:
    """Латинские двойники (fix_mixed_script_words) и регистр ФИО (normalize_name_case).

    Смена регистра может сделать букву двойником («W» — нет, «w» — да; «У» — нет,
    «у» — да), поэтому исправление повторяется, пока строка меняется: повторный вызов
    ничего не меняет.

    Args:
        text: Строка без невидимых символов и лишних пробелов.

    Returns:
        Исправленная строка.
    """
    fixed = fix_mixed_script_words(text)
    for _ in range(_FOLD_MAX_PASSES):
        step = fix_mixed_script_words(normalize_name_case(fixed))
        if step == fixed:
            break
        fixed = step
    return fixed


def fold_for_search(text: str) -> str:
    """Приводит текст к поисковой форме: нижний регистр, ё -> е, дореформенная орфография.

    «Василій», «Василiй», «Іоаннъ», «Анатолїа», «Ѳеодоръ» сводятся к «василий»,
    «иоанн», «анатолиа», «феодор», чтобы находиться по современному написанию.

    Латинские двойники исправляются до перевода в нижний регистр и так же, как при
    импорте (_fix_lookalikes_and_case, с нормализацией регистра): у заглавных M, T, H, B
    есть кириллические пары, у строчных m, t — нет, а h, b значат другие буквы. Поэтому
    «Mихаил», «Hиколай», вставленные в запрос, находят «Михаил», «Николай», а исходный
    текст реестра («ТУRNER») сворачивается так же, как сохранённая очищенная строка. Свёртка может сделать из кириллической буквы
    двойник латинской («aһmed» -> «aхmed»), после чего слово исправляется иначе,
    поэтому исправление и свёртка повторяются, пока строка меняется: результат
    устойчив (fold_for_search(fold_for_search(s)) == fold_for_search(s)), и надписи
    не перезаписываются при каждом повторном импорте.

    Args:
        text: Исходная строка.

    Returns:
        Строка в поисковой форме (пробелы не трогаются).
    """
    if not text:
        return ""
    if text.isascii():
        return text.lower()
    # Без латинских букв исправлять нечего, а регистр всё равно сбрасывается
    fixed = _fix_lookalikes_and_case(text) if LATIN_LETTER_RE.search(text) else text
    folded = fixed.lower().replace("ё", "е")
    if folded.isascii():
        return folded
    for _ in range(_FOLD_MAX_PASSES):
        step = fix_mixed_script_words(folded).translate(PREREFORM_FOLD)
        if "ъ" in step:
            step = FINAL_HARD_SIGN_RE.sub("", step)
        if step == folded:
            break
        folded = step
    return folded


def normalize_text(text: str) -> str:
    """Приводит строку к поисковой форме (fold_for_search) и схлопывает пробелы.

    Args:
        text: Исходная строка.

    Returns:
        Нормализованная строка.
    """
    if not text:
        return ""
    return WHITESPACE_RE.sub(" ", fold_for_search(text)).strip()


def parse_grave_type(raw_type: str | int | None) -> int:
    """Преобразует строковое название или код типа захоронения в числовой код (1, 2, 3).

    Args:
        raw_type: Значение поля GraveType из входного файла.

    Returns:
        Числовой код типа захоронения (по умолчанию 1).
    """
    if raw_type is None:
        return 1
    if isinstance(raw_type, int):
        return raw_type if raw_type in GRAVE_TYPE_LABELS else 1
    return GRAVE_TYPE_TO_CODE.get(raw_type.strip(), 1)


def format_grave_type(grave_type: int) -> str:
    """Возвращает человекочитаемое описание для кода типа захоронения.

    Args:
        grave_type: Числовой код (1, 2 или 3).

    Returns:
        Текстовое описание типа захоронения.
    """
    return GRAVE_TYPE_LABELS.get(grave_type, "гробом в землю")


def parse_has_tombstone(
    raw_val: str | int | bool | None, has_inscriptions: bool
) -> int:
    """Определяет флаг наличия надмогильного сооружения (1 или 0).

    Args:
        raw_val: Значение поля HasTombstone ('да'/'нет').
        has_inscriptions: Присутствуют ли непустые надписи на участке.

    Returns:
        1 при наличии памятника или надписей, иначе 0.
    """
    if has_inscriptions:
        return 1
    if raw_val is None:
        return 0
    if isinstance(raw_val, (int, bool)):
        return 1 if raw_val else 0
    val = str(raw_val).strip().lower()
    return 1 if val in ("да", "yes", "true", "1") else 0


def parse_place_number(place_number: str | None) -> tuple[str | None, str | None]:
    """Извлекает 3-значный код кладбища и номер участка/колумбария из шифра PlaceNumber.

    Args:
        place_number: Полный шифр места захоронения (например, 'ЗИ/002/3.3/1667').

    Returns:
        Кортеж (cemetery_code, plot_section).
    """
    if not place_number:
        return None, None
    cleaned = place_number.strip()
    if not cleaned:
        return None, None
    parts = cleaned.split("/")
    if len(parts) < 2:
        return None, None

    prefix = parts[0].strip()
    cemetery_code = parts[1].strip() or None

    if prefix in COLUMBARIUM_PREFIXES:
        plot_section = (
            parts[2].strip() if len(parts) >= 3 and parts[2].strip() else None
        )
    elif len(parts) >= 4:
        plot_section = "/".join(p.strip() for p in parts[2:-1]) or None
    elif len(parts) == 3:
        plot_section = parts[2].strip() or None
    else:
        plot_section = None

    return cemetery_code, plot_section


def split_inscription_cell(cell_text: str | None) -> list[str]:
    """Разбивает значение поля Inscription на список отдельных строк надписей.

    Поддерживает блоки 'Inscription:...\\n\\n' из табличных выгрузок, а также
    склеенные через точку с запятой ';' надписи разных людей в одном элементе.

    Args:
        cell_text: Сырое содержимое поля/ячейки Inscription.

    Returns:
        Список очищенных непустых строк надписей без префикса 'Inscription:'
        после clean_inscription_line (невидимые символы, двойники, регистр ФИО).
    """
    if not cell_text:
        return []
    normalized = cell_text.replace("\r\n", "\n")
    raw_blocks = normalized.split("\n\n")
    result: list[str] = []
    for block in raw_blocks:
        line = block.strip()
        if not line:
            continue
        if line.startswith("Inscription:"):
            line = line[len("Inscription:") :].strip()
        for part in line.split(";"):
            cleaned = clean_inscription_line(part)
            if cleaned:
                result.append(cleaned)
    return result


# Служебные слова и частицы в ФИО, которые пишутся строчными (кроме первого слова надписи)
NAME_CASE_LOWER_WORDS = frozenset({
    "оглы", "оглу", "кызы", "кизи", "улы", "уулу", "углы", "угли", "улэ", "кэзэ",
    "ибн", "бин", "бен", "фон", "дер", "де", "ван", "ди", "да", "ла", "ле", "дю",
    "ур", "урожд", "урожденная", "урождённая", "урожденный", "урождённый",
})
# Признак служебной записи (номер договора, шифр участка) — регистр в ней не трогается
_NAME_CASE_SERVICE_RE = re.compile(r"[\d№/]")
_NAME_CASE_WORD_RE = re.compile(r"[^\W\d_]+(?:-[^\W\d_]+)*")
# Римские цифры, в том числе набранные кириллическими «І» и «Х» («НИКОЛАЙ ІІ», «КАРЛ ХІІ»)
_NAME_CASE_ROMAN_RE = re.compile(
    r"^(?=[IVXLC])(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})$|^C{1,3}(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})$"
)
_ROMAN_CYRILLIC = str.maketrans("ІХ", "IX")


def _is_roman_numeral(token: str) -> bool:
    """Римская цифра до CCCXCIX, в том числе с кириллическими «І», «Х» («ХІІ»).

    Проверяется настоящая запись числа, поэтому имена из тех же букв («LILLI»,
    «CILLI») цифрами не считаются.
    """
    return bool(token) and bool(_NAME_CASE_ROMAN_RE.match(token.translate(_ROMAN_CYRILLIC)))
# Отчество, в том числе дореформенное «Ильичъ», «Іоанновичъ»
_NAME_CASE_PATRONYMIC_RE = re.compile(r"(?:вич|вна|ична|чна|ич)ъ?$")
_NAME_CASE_SEGMENT_STARTS = frozenset(" -(\"'«‘’`.")
_VOWELS = frozenset("аеёиоуыэюяіїѣѵѡaeiouy")
# Строка может требовать нормализации: две заглавные подряд или слово со строчной после пробела
# Дореформенные буквы (І, Ї, Ѣ, Ѳ, Ѵ, Ѡ) тоже буквы: «Казанцевъ Василій іоаннович»
_NAME_CASE_CANDIDATE_RE = re.compile(r"[A-ZА-ЯЁІЇѢѲѴѠ]{2}|\s[a-zа-яёіїѣѳѵѡ]")


def _title_name_token(token: str, lower_particles: bool) -> str:
    """Переводит слово в вид «Заглавная + строчные», учитывая дефисы, скобки и инициалы.

    Заглавной становится первая буква слова и каждая буква после дефиса, скобки, кавычки,
    апострофа или точки (`ТЕР-АКОПОВ` -> `Тер-Акопов`, `А.И.` -> `А.И.`). После `*`
    (неразборчивый символ) буква остаётся строчной: `МАЧ**КОВА` -> `Мач**кова`.

    Args:
        token: Слово без пробелов.
        lower_particles: Писать ли строчной частицу (`оглы`, `кызы`, `фон`...), если она
            составляет всё слово. Частица после дефиса (`ХАФИЗ-ОГЛЫ` -> `Хафиз-оглы`)
            пишется строчной всегда.

    Returns:
        Слово в нормализованном регистре.
    """
    # «УРОЖД.», «(УРОЖД.» — частица со знаками препинания вокруг
    if lower_particles and token.lower().strip("().,;:\"«»") in NAME_CASE_LOWER_WORDS:
        return token.lower()
    out: list[str] = []
    prev = " "
    for ch in token:
        if ch.isalpha():
            out.append(ch.upper() if prev in _NAME_CASE_SEGMENT_STARTS else ch.lower())
        else:
            out.append(ch)
        prev = ch
    result = "".join(out)
    if "-" in result:
        head, *tail = result.split("-")
        result = "-".join([head] + [t.lower() if t.lower() in NAME_CASE_LOWER_WORDS else t for t in tail])
    return result


def normalize_name_case(line: str) -> str:
    """Приводит регистр ФИО в строке надписи к виду «Фамилия Имя Отчество».

    Даты в конце строки не меняются. Правила:
      - ФИО целиком КАПСОМ -> каждое слово с заглавной (`ИВАНОВА АННА` -> `Иванова Анна`);
        частицы (`оглы`, `кызы`, `фон`...) — строчными, слитные инициалы без гласных
        (`ПМ`) и римские цифры (`II`) остаются заглавными;
      - в остальных строках исправляются только явные случаи: слово КАПСОМ из 4+ букв
        с гласной (`Ефремов ОЛЕГ`), две заглавные в начале слова (`ВАсильевна`), строчные
        имя или отчество (`Сергей михайлович`, `Филюшкин николай Иванович`);
      - записи с цифрами, `№` или `/` (договоры, шифры) и аббревиатуры (`СП`, `ДТиУ`)
        не меняются.

    Args:
        line: Строка надписи без префикса 'Inscription:'.

    Returns:
        Строка с нормализованным регистром ФИО.
    """
    if not _NAME_CASE_CANDIDATE_RE.search(line):
        # Быстрый путь для подавляющего большинства строк: нет двух заглавных подряд
        # и нет слова, начинающегося со строчной буквы после пробела
        return line
    parts = line.split(",")
    n_dates = 0
    while n_dates < len(parts) and DATE_TOKEN_RE.match(parts[len(parts) - 1 - n_dates].strip()):
        n_dates += 1
    fio = ",".join(parts[: len(parts) - n_dates])
    suffix = line[len(fio):]
    if not fio or _NAME_CASE_SERVICE_RE.search(fio) or not any(c.isalpha() for c in fio):
        return line

    tokens = re.split(r"(\s+)", fio)
    words = [t for t in tokens if t and not t.isspace()]

    if fio.isupper():
        fixed: list[str] = []
        word_idx = 0
        for tok in tokens:
            if not tok or tok.isspace():
                fixed.append(tok)
                continue
            letters = [c for c in tok if c.isalpha()]
            if len(letters) <= 1 or CAPS_STAR_INITIALS_RE.fullmatch(tok):
                # Инициал (в том числе после `*`: `*А И`) и инициалы через звёздочки
                # (`А*И*`) остаются как есть
                fixed.append(tok)
            elif _is_roman_numeral(tok) and word_idx > 0:
                fixed.append(tok)
            elif len(letters) <= 3 and not any(c.lower() in _VOWELS for c in letters):
                fixed.append(tok)
            else:
                fixed.append(_title_name_token(tok, lower_particles=word_idx > 0))
            word_idx += 1
        return "".join(fixed) + suffix

    first_capitalized = bool(words) and words[0][:1].isupper()
    fixed = []
    word_idx = 0
    for tok in tokens:
        if not tok or tok.isspace():
            fixed.append(tok)
            continue
        new_tok = tok
        if _NAME_CASE_WORD_RE.fullmatch(tok):
            low = tok.lower()
            if tok.isupper():
                if (
                    len(tok) >= 4
                    and any(c in _VOWELS for c in low)
                    and not (_is_roman_numeral(tok) and word_idx > 0)
                ):
                    new_tok = _title_name_token(tok, lower_particles=word_idx > 0)
            elif len(tok) >= 4 and tok[:2].isupper() and tok[2:].islower():
                new_tok = tok[0] + tok[1:].lower()
            elif (
                tok.islower()
                and first_capitalized
                and word_idx in (1, 2)
                and low not in NAME_CASE_LOWER_WORDS
                and (
                    _NAME_CASE_PATRONYMIC_RE.search(low)
                    or (
                        word_idx == 1
                        and len(words) > 2
                        and _NAME_CASE_PATRONYMIC_RE.search(words[2].lower())
                    )
                )
            ):
                new_tok = _title_name_token(tok, lower_particles=False)
        fixed.append(new_tok)
        word_idx += 1
    return "".join(fixed) + suffix


def inscription_compare_key(line: str) -> str:
    """Ключ сравнения надписей: нижний регистр, ё -> е, пробелы схлопнуты в один,
    латинские двойники приведены к кириллице.

    В реестре один и тот же человек нередко записан дважды, и строки отличаются
    только двойным пробелом («Кокорин(а) А  В» и «Кокорин(а) А В»). Двойники в ключе
    нужны, чтобы смена правил очистки (fix_mixed_script_words) не задваивала надпись
    при повторном импорте: сохранённая «Марі*» и та же строка из выгрузки, очищенная
    по-новому в «Mapi*», — одна надпись.

    Args:
        line: Строка надписи.

    Returns:
        Нормализованная строка для сравнения.
    """
    key = line.lower().replace("ё", "е")
    key = key.translate(COMPARE_LATIN_TO_CYRILLIC)
    return WHITESPACE_RE.sub(" ", key).strip()


def deduplicate_inscriptions(lines: list[str]) -> list[str]:
    """Выполняет регистронезависимую префиксную дедупликацию надписей на одном участке.

    Строки сравниваются по inscription_compare_key (без учёта регистра, ё/е и числа
    пробелов). Если строка A является префиксом строки B на том же участке, оставляется
    более полная строка B. При полном совпадении предпочтение отдаётся строке в смешанном
    регистре перед строкой КАПСОМ, а при равном регистре — строке без лишних пробелов.

    Args:
        lines: Исходный список строк надписей на участке.

    Returns:
        Дедуплицированный список строк с сохранением порядка.
    """
    cleaned = [line.strip() for line in lines if line and line.strip()]
    if len(cleaned) <= 1:
        return cleaned

    norms = [inscription_compare_key(line) for line in cleaned]

    # Шаг 1: схлопывание дублей, совпадающих с точностью до регистра и пробелов
    unique_lines: list[str] = []
    unique_norms: list[str] = []
    norm_to_idx: dict[str, int] = {}

    for line, norm in zip(cleaned, norms):
        if norm in norm_to_idx:
            idx = norm_to_idx[norm]
            existing = unique_lines[idx]
            if existing.isupper() != line.isupper():
                if existing.isupper():
                    unique_lines[idx] = line
            elif len(line) < len(existing) or (
                len(line) == len(existing)
                and sum(map(_COMPARE_RICHER.__contains__, line))
                > sum(map(_COMPARE_RICHER.__contains__, existing))
            ):
                # При равной длине — строка с «һ», «ь»: в «Ибраһимов» буква прочитана
                # по строчной h, в «Ибранимов» — угадана по H капсом
                unique_lines[idx] = line
        else:
            norm_to_idx[norm] = len(unique_lines)
            unique_lines.append(line)
            unique_norms.append(norm)

    if len(unique_lines) <= 1:
        return unique_lines

    # Шаг 2: отбрасывание строк, являющихся строгим префиксом другой строки участка
    result: list[str] = []
    n = len(unique_lines)
    for i in range(n):
        norm_i = unique_norms[i]
        len_i = len(norm_i)
        is_strict_prefix = False
        for j in range(n):
            if i != j and len(unique_norms[j]) > len_i:
                if unique_norms[j].startswith(norm_i):
                    is_strict_prefix = True
                    break
        if not is_strict_prefix:
            result.append(unique_lines[i])

    return result


def _classify_date_token(token: str) -> tuple[int, int | None]:
    """Определяет ранг примитива даты и извлекает числовой год (если есть).

    Args:
        token: Токен даты ('DD.MM.YYYY', 'год YYYY', 'месяц MM', 'день DD').

    Returns:
        Кортеж (rank, year), где rank: 1=день, 2=месяц, 3=год, 99=полная дата.
    """
    m_full = FULL_DATE_RE.match(token)
    if m_full:
        year = int(m_full.group(1))
        return 99, (year if year > 0 else None)

    if token.startswith("год"):
        m_year = YEAR_TOKEN_RE.match(token)
        if m_year:
            year = int(m_year.group(1))
            return 3, (year if year > 0 else None)
        return 3, None

    if token.startswith("месяц"):
        return 2, None

    return 1, None


def _group_date_tokens(date_tokens: list[str]) -> list[tuple[str, int | None]]:
    """Группирует последовательность примитивов дат в логические даты (рождения / смерти).

    Каждая логическая дата состоит либо из одного токена DD.MM.YYYY, либо из 1–2 токенов
    в строго возрастающем порядке единиц (день -> месяц, день -> год, месяц -> год).

    Args:
        date_tokens: Список токенов дат в порядке слева направо.

    Returns:
        Список кортежей (raw_date_str, year_int_or_none).
    """
    if not date_tokens:
        return []

    grouped: list[tuple[str, int | None]] = []
    curr_tokens: list[str] = []
    curr_rank = 0
    curr_year: int | None = None

    for token in date_tokens:
        rank, year = _classify_date_token(token)
        if len(curr_tokens) == 1 and curr_rank < rank <= 3:
            curr_tokens.append(token)
            curr_rank = 99
            if year is not None:
                curr_year = year
            grouped.append((",".join(curr_tokens), curr_year))
            curr_tokens = []
            curr_year = None
        else:
            if curr_tokens:
                grouped.append((",".join(curr_tokens), curr_year))
            if rank == 99:
                grouped.append((token, year))
                curr_tokens = []
                curr_rank = 0
                curr_year = None
            else:
                curr_tokens = [token]
                curr_rank = rank
                curr_year = year

    if curr_tokens:
        grouped.append((",".join(curr_tokens), curr_year))

    return grouped


def _split_trailing_dates(line: str) -> tuple[str, list[str]]:
    """Отщепляет справа налево токены дат от строки надписи.

    Args:
        line: Исходная строка надписи без префикса 'Inscription:'.

    Returns:
        Кортеж (fio_part, date_tokens), где date_tokens упорядочены слева направо.
    """
    parts = line.strip().split(",")
    date_tokens_rev: list[str] = []
    while parts and DATE_TOKEN_RE.match(parts[-1].strip()):
        date_tokens_rev.append(parts.pop().strip())
    return ",".join(parts).strip(), list(reversed(date_tokens_rev))


def parse_inscription_line(raw_line: str) -> ParsedPerson:
    """Разбирает строку надписи справа налево на ФИО и даты согласно грамматике SPEC.md.

    Args:
        raw_line: Строка надписи без префикса 'Inscription:'.

    Returns:
        Структура ParsedPerson с выделенными ФИО, нормализованным текстом и датами.
    """
    line = raw_line.strip()
    fio_raw, date_tokens = _split_trailing_dates(line)
    logical_dates = _group_date_tokens(date_tokens)
    # «А***Алексеевна»: после нечитаемых букв без пробела начинается новое слово
    fio_norm = normalize_text(split_star_words(fio_raw))
    words = WORD_RE.findall(fio_norm)

    surname = words[0] if len(words) > 0 else None
    firstname = words[1] if len(words) > 1 else None
    patronymic = words[2] if len(words) > 2 else None

    birth_year: int | None = None
    birth_date_raw: str | None = None
    death_year: int | None = None
    death_date_raw: str | None = None
    single_date_year: int | None = None
    single_date_raw: str | None = None

    if len(logical_dates) == 1:
        single_date_raw, single_date_year = logical_dates[0]
    elif len(logical_dates) >= 2:
        birth_date_raw, birth_year = logical_dates[0]
        death_date_raw, death_year = logical_dates[1]

    return ParsedPerson(
        raw_line=line,
        surname=surname,
        firstname=firstname,
        patronymic=patronymic,
        fio_norm=fio_norm,
        birth_year=birth_year,
        birth_date_raw=birth_date_raw,
        death_year=death_year,
        death_date_raw=death_date_raw,
        single_date_year=single_date_year,
        single_date_raw=single_date_raw,
    )


def _polygon_ring_area_m2(ring: list[list[float]]) -> float:
    """Вычисляет приближённую площадь кольца полигона WGS84 в квадратных метрах.

    Args:
        ring: Список координатных пар [lon, lat] внешнего контура полигона.

    Returns:
        Приближённая площадь полигона в квадратных метрах (0.0 при некорректных данных).
    """
    if len(ring) < 3:
        return 0.0
    try:
        lat0_rad = math.radians(float(ring[0][1]))
        m_per_deg_lat = 111_132.92
        m_per_deg_lon = 111_412.84 * math.cos(lat0_rad)

        area = 0.0
        n = len(ring)
        for i in range(n):
            x1 = float(ring[i][0]) * m_per_deg_lon
            y1 = float(ring[i][1]) * m_per_deg_lat
            x2 = float(ring[(i + 1) % n][0]) * m_per_deg_lon
            y2 = float(ring[(i + 1) % n][1]) * m_per_deg_lat
            area += x1 * y2 - x2 * y1
        return abs(area) * 0.5
    except (ValueError, TypeError, IndexError):
        return 0.0


def _polygon_ring_centroid(
    ring: list[list[float]],
) -> tuple[float | None, float | None]:
    """Вычисляет приближённый центроид (lon, lat) внешнего кольца полигона.

    Args:
        ring: Список вершин [lon, lat] кольца полигона.

    Returns:
        Кортеж (lon, lat), округлённый до 6 знаков, или (None, None).
    """
    if not ring:
        return None, None
    pts = ring[:-1] if len(ring) > 1 and ring[0] == ring[-1] else ring
    if not pts:
        return None, None
    try:
        lon = round(sum(float(pt[0]) for pt in pts) / len(pts), 6)
        lat = round(sum(float(pt[1]) for pt in pts) / len(pts), 6)
        return lon, lat
    except (ValueError, TypeError, IndexError):
        return None, None


def _parse_geo_obj(raw: dict[str, Any] | str | None) -> dict[str, Any] | None:
    """Преобразует словарь или строковую сериализацию geoData (JSON или Apache POI) в dict.

    Args:
        raw: Словарь GeoJSON или строковое представление геометрии.

    Returns:
        Разобранный словарь с ключами 'type' и 'coordinates' либо None.
    """
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.startswith('{"') or s.startswith("{ "):
        try:
            obj = json.loads(s)
            return obj if isinstance(obj, dict) else None
        except json.JSONDecodeError:
            pass
    c_idx = s.find("coordinates=")
    if c_idx != -1:
        r_idx = s.rfind("]")
        if r_idx > c_idx:
            try:
                coords = json.loads(s[c_idx + 12 : r_idx + 1])
            except json.JSONDecodeError:
                return None
            gtype = "Polygon"
            t_idx = s.find("type=", r_idx)
            if t_idx == -1:
                t_idx = s.find("type=")
            if t_idx != -1:
                tail = s[t_idx + 5 :].rstrip("}")
                gtype = tail.split(",", 1)[0].strip()
            return {"type": gtype, "coordinates": coords}
    return None


def extract_geo_info(
    geo_data: dict[str, Any] | str | None,
    geodata_center: dict[str, Any] | str | None = None,
) -> tuple[float | None, float | None, float | None]:
    """Извлекает координаты (lon, lat) и площадь (area) из полей geoData / geodata_center.

    Поддерживает как словари GeoJSON, так и строковое представление Apache POI из .xlsx/.csv.

    Args:
        geo_data: Поле geoData (Polygon / MultiPolygon / Point).
        geodata_center: Поле geodata_center (Point).

    Returns:
        Кортеж (lon, lat, area).
    """
    lon: float | None = None
    lat: float | None = None
    area: float | None = None

    center_obj = _parse_geo_obj(geodata_center)
    if isinstance(center_obj, dict):
        coords = center_obj.get("coordinates")
        if isinstance(coords, list) and len(coords) >= 2:
            try:
                lon = round(float(coords[0]), 6)
                lat = round(float(coords[1]), 6)
            except (ValueError, TypeError):
                lon, lat = None, None

    geo_obj = _parse_geo_obj(geo_data)
    if isinstance(geo_obj, dict):
        gtype = geo_obj.get("type")
        coords = geo_obj.get("coordinates")
        if gtype == "Point" and isinstance(coords, list) and len(coords) >= 2:
            if lon is None:
                try:
                    lon = round(float(coords[0]), 6)
                    lat = round(float(coords[1]), 6)
                except (ValueError, TypeError):
                    lon, lat = None, None
        elif gtype == "Polygon" and isinstance(coords, list) and coords:
            outer = coords[0]
            if isinstance(outer, list) and outer:
                if lon is None:
                    lon, lat = _polygon_ring_centroid(outer)
                raw_area = _polygon_ring_area_m2(outer)
                if raw_area > 0:
                    area = round(raw_area, 2)
        elif gtype == "MultiPolygon" and isinstance(coords, list) and coords:
            total_area = 0.0
            first_ring = None
            for poly in coords:
                if isinstance(poly, list) and poly and isinstance(poly[0], list):
                    if first_ring is None:
                        first_ring = poly[0]
                    total_area += _polygon_ring_area_m2(poly[0])
            if lon is None and first_ring:
                lon, lat = _polygon_ring_centroid(first_ring)
            if total_area > 0:
                area = round(total_area, 2)

    return lon, lat, area


def build_extra_map_urls(
    lon: float | None, lat: float | None
) -> tuple[str | None, str | None, str | None]:
    """Формирует ссылки на Google Maps, OpenStreetMap и nakarte.me (Bing Satellite).

    Args:
        lon: Долгота участка (если известна).
        lat: Широта участка (если известна).

    Returns:
        Кортеж (google_url, osm_url, nakarte_url).
    """
    if lon is None or lat is None:
        return None, None, None
    google_url = f"https://www.google.com/maps?q={lat},{lon}&ll={lat},{lon}&z=18"
    osm_url = f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=19/{lat}/{lon}"
    nakarte_url = (
        f"https://nakarte.me/#m=18/{lat}/{lon}&l=I&r={lat}/{lon}/{lat}°%20{lon}°"
    )
    return google_url, osm_url, nakarte_url


def build_urls(
    global_id: int, lon: float | None, lat: float | None
) -> tuple[str | None, str | None]:
    """Формирует детерминированные ссылки на Яндекс.Карты (домен yandex.ru) и Google Maps.

    Args:
        global_id: Идентификатор участка.
        lon: Долгота участка (если известна).
        lat: Широта участка (если известна).

    Returns:
        Кортеж (ya_url, google_url).
    """
    _ = global_id
    if lon is None or lat is None:
        return None, None
    ya_url = (
        f"https://yandex.ru/maps/?ll={lon}%2C{lat}"
        f"&lang=ru&mode=search&text={lat}%2C{lon}&z=17"
    )
    google_url = f"https://www.google.com/maps?q={lat},{lon}&ll={lat},{lon}&z=18"
    return ya_url, google_url


MAX_PLAUSIBLE_AGE = 125


def _raw_date_bounds(raw_date: str | None) -> tuple[datetime.date, datetime.date] | None:
    """Возвращает самый ранний и самый поздний возможный день для сырой даты из БД.

    Поддерживаются 'ДД.ММ.ГГГГ', 'год ГГГГ', 'месяц ММ,год ГГГГ', 'день ДД,год ГГГГ'.
    Без года или с неразборчивыми цифрами ('год 19**') возвращает None.

    Args:
        raw_date: Сырая строка даты (birth_date_raw или death_date_raw).

    Returns:
        Кортеж (первый возможный день, последний возможный день) или None.
    """
    if not raw_date:
        return None
    day: int | None = None
    month: int | None = None
    year: int | None = None
    for tok in (t.strip() for t in raw_date.split(",")):
        m = FULL_DATE_RE.match(tok)
        if m:
            day, month, year = int(tok[0:2]), int(tok[3:5]), int(m.group(1))
            continue
        m = re.match(r"^(год|месяц|день)\s*(\d+)$", tok)
        if not m:
            if tok:
                return None
            continue
        value = int(m.group(2))
        if m.group(1) == "год":
            year = value if len(m.group(2)) == 4 else None
        elif m.group(1) == "месяц":
            month = value
        else:
            day = value
    if year is None or (month is not None and not 1 <= month <= 12):
        return None
    try:
        if month is None:
            if day is not None:
                # День без месяца даёт мало: считаем как известный только год
                day = None
            return datetime.date(year, 1, 1), datetime.date(year, 12, 31)
        last_day = calendar.monthrange(year, month)[1]
        if day is None:
            return datetime.date(year, month, 1), datetime.date(year, month, last_day)
        exact = datetime.date(year, month, day)
    except ValueError:
        return None
    return exact, exact


def _full_years(born: datetime.date, died: datetime.date) -> int:
    """Число полных лет между двумя датами."""
    return died.year - born.year - ((died.month, died.day) < (born.month, born.day))


def _years_word(n: int) -> str:
    """Слово «год/года/лет» для числа n."""
    if n % 100 in (11, 12, 13, 14):
        return "лет"
    if n % 10 == 1:
        return "год"
    if n % 10 in (2, 3, 4):
        return "года"
    return "лет"


def format_age(birth_raw: str | None, death_raw: str | None) -> str:
    """Возраст по датам рождения и смерти: точный или приблизительный, если даты неполные.

    Примеры:
        '16.03.1954', '18.12.2015' -> '61 год'
        'год 1895', 'год 1925' -> '≈ 29–30 лет'
        'месяц 05,год 1900', '20.05.1950' -> '≈ 49–50 лет'
        '01.02.2000', '10.05.2000' -> 'меньше года'

    Args:
        birth_raw: Сырая дата рождения из БД.
        death_raw: Сырая дата смерти из БД.

    Returns:
        Строка возраста или пустая строка, если обеих дат нет или они противоречивы.
    """
    birth = _raw_date_bounds(birth_raw)
    death = _raw_date_bounds(death_raw)
    if birth is None or death is None:
        return ""
    age_min = _full_years(birth[1], death[0])
    age_max = _full_years(birth[0], death[1])
    if age_max < 0 or age_max > MAX_PLAUSIBLE_AGE:
        return ""
    age_min = max(age_min, 0)
    if age_min == age_max:
        return "меньше года" if age_max == 0 else f"{age_max} {_years_word(age_max)}"
    if age_max == 1 and age_min == 0:
        return "≈ год"
    return f"≈ {age_min}–{age_max} {_years_word(age_max)}"


def format_raw_date(raw_date: str | None) -> str:
    """Преобразует сырое представление даты из БД в компактную читаемую строку.

    Примеры:
        '16.03.1954' -> '16.03.1954'
        'год 1894' -> '1894'
        'месяц 06,год 1897' -> '06.1897'
        'день 15,год 1922' -> '15.**.1922'
        'день 08,месяц 02' -> '08.02.****'

    Args:
        raw_date: Сырая строка даты (birth_date_raw, death_date_raw или single_date_raw).

    Returns:
        Читаемая строка даты или пустая строка.
    """
    if not raw_date:
        return ""
    tokens = [t.strip() for t in raw_date.split(",") if t.strip()]
    if not tokens:
        return ""
    if len(tokens) == 1 and "." in tokens[0]:
        return tokens[0]

    day: str | None = None
    month: str | None = None
    year: str | None = None
    for tok in tokens:
        if tok.startswith("год"):
            year = tok[3:].strip()
        elif tok.startswith("месяц"):
            month = tok[5:].strip()
        elif tok.startswith("день"):
            day = tok[4:].strip()

    if year and not month and not day:
        return year
    if month and year and not day:
        return f"{month}.{year}"
    if day or month or year:
        return f"{day or '**'}.{month or '**'}.{year or '****'}"
    return ", ".join(tokens)


def split_display_inscription(
    raw_line: str,
    birth_date_raw: str | None = None,
    death_date_raw: str | None = None,
    single_date_raw: str | None = None,
) -> tuple[str, str]:
    """Разделяет строку надписи на исходное ФИО и читаемую строку дат.

    Args:
        raw_line: Исходная строка надписи из базы данных.
        birth_date_raw: Сырая строка даты рождения (если есть).
        death_date_raw: Сырая строка даты смерти (если есть).
        single_date_raw: Сырая строка единственной даты (если есть).

    Returns:
        Кортеж (fio_display, dates_display).
    """
    fio_raw, _ = _split_trailing_dates(raw_line)
    fio_display = fio_raw.strip(" ,")

    b_fmt = format_raw_date(birth_date_raw)
    d_fmt = format_raw_date(death_date_raw)
    s_fmt = format_raw_date(single_date_raw)

    if b_fmt and d_fmt:
        dates_display = f"{b_fmt} – {d_fmt}"
    elif b_fmt or d_fmt:
        dates_display = f"{b_fmt or '?'} – {d_fmt or '?'}"
    elif s_fmt:
        dates_display = s_fmt
    else:
        dates_display = ""

    return fio_display, dates_display


def format_display_inscription(
    raw_line: str,
    birth_date_raw: str | None = "",
    death_date_raw: str | None = "",
    single_date_raw: str | None = "",
) -> str:
    """Форматирует надпись на памятнике в единую строку вида 'ФИО (даты)' для CLI и CSV.

    Args:
        raw_line: Исходная строка надписи из базы данных.
        birth_date_raw: Сырая строка даты рождения (если есть).
        death_date_raw: Сырая строка даты смерти (если есть).
        single_date_raw: Сырая строка единственной даты (если есть).

    Returns:
        Строка вида 'ФИО (даты)' или 'ФИО' (с подстановкой 'ФИО не указано' при пустом ФИО).
    """
    fio_disp, dates_disp = split_display_inscription(
        raw_line,
        birth_date_raw or None,
        death_date_raw or None,
        single_date_raw or None,
    )
    fio_part = fio_disp or "ФИО не указано"
    return f"{fio_part} ({dates_disp})" if dates_disp else fio_part
