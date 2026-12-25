package ru.bz3x.assistant

/** Русский текст: имя «Той», числа словами, подготовка ответа к озвучке. */
object Words {
    // «Той» будит только как обращение: «той же», «той стороной», «по той дороге» не будят.
    val NAMES = setOf("той", "тои", "toy", "тоя")
    private val CALLS = setOf("эй", "слушай", "окей", "ок")
    private val NOT = Regex("^(же|сам|сторон|котор|где|что|ночью|зимой|летом|весной|осенью|дорог|улиц|машин)")
    private val LEAD = Regex("^\\s*(?:(?:эй|слушай|окей|ок)[\\s,]+)?(?:той|тои|тоя|toy)(?:$|[\\s,.!?—-]+)(.*)$", RegexOption.IGNORE_CASE)

    fun clean(w: String) = w.lowercase().trim().trim(',', '.', '!', '?', '—', '-')

    /** Остаток фразы после имени в начале или null, если фраза не обращена к Той. */
    fun afterName(text: String): String? {
        val m = LEAD.find(text) ?: return null
        val rest = m.groupValues[1].trim()
        if (NOT.containsMatchIn(clean(rest.substringBefore(' ')))) return null
        return rest
    }

    fun stripName(text: String) = afterName(text) ?: text.trim()

    fun isCall(w: String) = clean(w) in CALLS
    fun isName(w: String) = clean(w) in NAMES
    fun blocksName(next: String) = NOT.containsMatchIn(clean(next))

    private val UNITS = mapOf(
        "ноль" to 0, "один" to 1, "одну" to 1, "одна" to 1, "первый" to 1, "два" to 2, "две" to 2, "второй" to 2,
        "три" to 3, "третий" to 3, "четыре" to 4, "пять" to 5, "шесть" to 6, "семь" to 7, "восемь" to 8, "девять" to 9,
        "десять" to 10, "одиннадцать" to 11, "двенадцать" to 12, "тринадцать" to 13, "четырнадцать" to 14,
        "пятнадцать" to 15, "шестнадцать" to 16, "семнадцать" to 17, "восемнадцать" to 18, "девятнадцать" to 19,
        "максимум" to 100, "полную" to 100, "половину" to 50,
    )
    private val TENS = mapOf(
        "двадцать" to 20, "тридцать" to 30, "сорок" to 40, "пятьдесят" to 50, "шестьдесят" to 60,
        "семьдесят" to 70, "восемьдесят" to 80, "девяносто" to 90, "сто" to 100,
    )

    /** Первое число во фразе: цифрами («22», «22,5») или словами («двадцать два»). */
    fun number(text: String): Double? {
        Regex("(-?\\d+(?:[.,]\\d+)?)").find(text)?.let { return it.value.replace(',', '.').toDoubleOrNull() }
        val ws = text.lowercase().split(Regex("[^а-яё]+")).filter { it.isNotEmpty() }
        for (i in ws.indices) {
            TENS[ws[i]]?.let { t -> return (t + (ws.getOrNull(i + 1)?.let { UNITS[it] }?.takeIf { it in 1..9 } ?: 0)).toDouble() }
            UNITS[ws[i]]?.let { return it.toDouble() }
        }
        return null
    }

    fun plural(n: Long, one: String, few: String, many: String): String {
        val a = kotlin.math.abs(n) % 100
        val b = a % 10
        return when {
            a in 11..14 -> many
            b == 1L -> one
            b in 2..4 -> few
            else -> many
        }
    }

    fun deg(n: Int) = "$n " + plural(n.toLong(), "градус", "градуса", "градусов")

    /** Ответ облака к озвучке: без ссылок и разметки, знаки словами, чтобы голос не читал «процент-знак». */
    fun forSpeech(src: String): String {
        var t = src.replace(Regex("https?://\\S+"), "").replace(Regex("[*_#`>|]"), " ")
        t = Regex("(-?\\d+)\\s*°\\s*[CС]?").replace(t) { m -> m.groupValues[1] + " " + plural(m.groupValues[1].toLong(), "градус", "градуса", "градусов") }
        t = Regex("(\\d+)\\s*%").replace(t) { m -> m.groupValues[1] + " " + plural(m.groupValues[1].toLong(), "процент", "процента", "процентов") }
        t = Regex("(\\d+)\\s*км/ч").replace(t) { m -> m.groupValues[1] + " " + plural(m.groupValues[1].toLong(), "километр", "километра", "километров") + " в час" }
        t = Regex("(\\d+)\\s*км\\b").replace(t) { m -> m.groupValues[1] + " " + plural(m.groupValues[1].toLong(), "километр", "километра", "километров") }
        t = Regex("(\\d+)\\s*₽").replace(t) { m -> m.groupValues[1] + " " + plural(m.groupValues[1].toLong(), "рубль", "рубля", "рублей") }
        t = Regex("\\$\\s*(\\d+)").replace(t) { m -> m.groupValues[1] + " " + plural(m.groupValues[1].toLong(), "доллар", "доллара", "долларов") }
        t = t.replace("—", ", ").replace("–", ", ").replace(Regex("\\s+"), " ").trim()
        return t
    }

    /** Предложения для озвучки по одному: первое звучит раньше, пока готовится следующее. */
    fun sentences(t: String): List<String> =
        Regex("[^.!?…]+[.!?…]*").findAll(t).map { it.value.trim() }.filter { it.isNotEmpty() }.toList()
}
