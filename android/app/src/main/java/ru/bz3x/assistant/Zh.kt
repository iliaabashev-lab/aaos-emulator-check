package ru.bz3x.assistant

/**
 * Перевод китайских надписей магнитолы на русский. Чистый Kotlin без Android: проверяется обычным тестом (ZhTest).
 *
 * Словарь: строки «китайский<TAB>русский», перевод строки внутри записан как \n. Большая часть взята из самой прошивки
 * (там, где у приложения есть и китайский, и русский), остальное переведено для этой машины. Надписи с подстановкой
 * («已连接%s») становятся шаблонами. Чего нет в словаре, остаётся китайским: догадок на экране машины быть не должно.
 */
class Zh(lines: Sequence<String>) {
    private class Form(val re: Regex, val out: String, val order: List<Int>, val anchor: String)

    private val exact = HashMap<String, String>()
    private val raw = ArrayList<Pair<String, String>>()
    private val forms by lazy { raw.mapNotNull { (z, r) -> form(z, r) }.sortedByDescending { it.anchor.length } }
    private val cache = object : LinkedHashMap<String, String>(256, 0.75f, true) {
        override fun removeEldestEntry(e: MutableMap.MutableEntry<String, String>) = size > 3000
    }

    val size: Int get() = exact.size + raw.size

    init {
        for (line in lines) {
            val cut = line.indexOf('\t')
            if (cut <= 0) continue
            val z = line.substring(0, cut).replace("\\n", "\n")
            val r = line.substring(cut + 1).trimEnd('\r').replace("\\n", "\n").trim()
            if (r.isEmpty() || !has(z)) continue
            if (SPEC.containsMatchIn(z)) raw += z to r else exact.putIfAbsent(key(z), r)
        }
    }

    /** Русский текст или null, если перевести целиком нельзя. */
    @Synchronized
    fun tr(text: String): String? {
        if (!has(text)) return null
        // Соглашения и политики: только готовый перевод целиком, без разбора по шаблонам.
        if (text.length > 600) return exact[key(text)]?.takeIf { !has(it) }
        cache[text]?.let { return it.ifEmpty { null } }
        val r = whole(text, 0)?.takeIf { !has(it) }
        cache[text] = r ?: ""
        return r
    }

    private fun whole(text: String, depth: Int): String? {
        val t = text.trim()
        exact[key(t)]?.let { return it + tail(t, it) }
        if (depth > 2) return null
        byForm(t, depth)?.let { return it }
        if ('\n' in t) {
            val parts = t.split('\n').map { if (has(it)) whole(it, depth + 1) else it.trim() }
            if (parts.all { it != null }) return parts.joinToString("\n")
        }
        // «1、请重新插拔枪»: предупреждения машины пронумерованы, в словаре сами предложения.
        NUMBER.matchEntire(t)?.let { m ->
            whole(m.groupValues[2], depth + 1)?.let { return "${m.groupValues[1]}. $it" }
        }
        return pieces(t)
    }

    private fun byForm(t: String, depth: Int): String? {
        val flat = key(t)
        for (f in forms) {
            if (f.anchor !in flat) continue
            val m = f.re.matchEntire(t) ?: continue
            val got = m.groupValues.drop(1).map { it.trim() }
            val vals = got.map { if (has(it)) whole(it, depth + 1) else it }
            if (vals.any { it == null }) continue
            var i = 0
            return SPEC.replace(f.out) { s ->
                if (s.value == "%%") "%" else {
                    val n = s.groupValues[1].removeSuffix("$").toIntOrNull() ?: ++i
                    val at = f.order.indexOf(n)
                    vals.getOrNull(at) ?: ""
                }
            }.trim()
        }
        return null
    }

    /** «12月25日 星期五», «剩余80公里»: каждый кусок иероглифов должен найтись в словаре, иначе перевода нет. */
    private fun pieces(t: String): String? {
        var s = DATE.replace(t) { m ->
            val month = MONTHS.getOrNull(m.groupValues[1].toInt() - 1) ?: return@replace m.value
            "${m.groupValues[2].toInt()} $month"
        }
        s = YEAR.replace(s) { "${it.groupValues[1]} г. " }
        var ok = true
        s = RUN.replace(s) { m ->
            val r = exact[key(m.value)] ?: verb(m.value)
            if (r == null) { ok = false; m.value } else {
                val before = if (m.range.first > 0 && s[m.range.first - 1].isLetterOrDigit()) " " else ""
                val after = if (m.range.last + 1 < s.length && s[m.range.last + 1].isLetterOrDigit()) " " else ""
                before + r + after
            }
        }
        if (!ok) return null
        // «Заряд：80%»: широкие китайские знаки становятся обычными, после них нужен пробел.
        s = s.replace(MARKS) { m -> "${WIDE[m.value[0]] ?: m.value} " }.replace('（', '(').replace('）', ')')
        return s.replace(Regex(" {2,}"), " ").trim()
    }

    /** «开启车窗通风»: действие и известное название. Двоеточие вместо согласования: «Включить: проветривание». */
    private fun verb(run: String): String? {
        for ((z, r) in VERBS) if (run.startsWith(z)) exact[key(run.removePrefix(z))]?.let { return "$r: $it" }
        return null
    }

    private fun form(z: String, r: String): Form? {
        val re = StringBuilder()
        val order = ArrayList<Int>()
        var anchor = ""
        var auto = 0
        var from = 0
        fun literal(part: String) {
            val k = key(part, false)
            if (k.length > anchor.length) anchor = k
            for (c in part) {
                if (c.isWhitespace()) continue
                re.append("\\s*").append(WIDE[c]?.let { "[" + esc(c) + esc(it) + "]" } ?: esc(c))
            }
            re.append("\\s*")
        }
        for (m in SPEC.findAll(z)) {
            literal(z.substring(from, m.range.first))
            from = m.range.last + 1
            if (m.value == "%%") { re.append('%'); continue }
            order += m.groupValues[1].removeSuffix("$").toIntOrNull() ?: ++auto
            re.append(if (m.value.last() in "df") "([-+]?[\\d.,:]+)" else "(.{1,80}?)")
        }
        literal(z.substring(from))
        // Шаблон из одной подстановки подошёл бы к чему угодно.
        if (!has(anchor)) return null
        return Form(Regex(re.toString(), RegexOption.DOT_MATCHES_ALL), r, order, anchor)
    }

    private fun tail(source: String, ru: String) = if (source.last() in ":：" && ru.last() != ':') ":" else ""

    companion object {
        private val SPEC = Regex("%(\\d+\\$)?[-+0-9.,]*[sdf]|%%")
        private val RUN = Regex("[\\u3400-\\u9fff]+")
        private val DATE = Regex("(\\d{1,2})\\s*月\\s*(\\d{1,2})\\s*日")
        private val YEAR = Regex("(\\d{4})\\s*年\\s*")
        private val MONTHS = listOf("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря")
        private val WIDE = mapOf('（' to '(', '）' to ')', '：' to ':', '，' to ',', '！' to '!', '？' to '?', '；' to ';', '。' to '.', '～' to '~', '“' to '"', '”' to '"', '【' to '[', '】' to ']')
        private val VERBS = listOf("开启" to "Включить", "打开" to "Открыть", "关闭" to "Выключить")
        private val MARKS = Regex("[：，！？；。]")
        private const val END = ":.…!~,"
        private val NUMBER = Regex("(\\d{1,2})\\s*[、.．:：]\\s*(\\D.*)")

        /** Место картинки в надписи завода: «图标 [ic_car_warn_a02_battery] 常亮», на экране там сам значок. */
        private val ICON = Regex("\\[ic\\w+]|\\uFFFC")

        private fun esc(c: Char) = if (c.isLetterOrDigit()) c.toString() else "\\" + c

        fun has(s: CharSequence) = s.any { it in '\u3400'..'\u9fff' }

        /** Ключ словаря: без пробелов, узкая пунктуация, без знаков в конце. Сами слова не меняются. */
        fun key(s: String, cut: Boolean = true): String {
            val b = StringBuilder(s.length)
            for (c in if ('[' in s || '\uFFFC' in s) ICON.replace(s, "") else s) if (!c.isWhitespace() && c != '\u3000' && c != '\u200b') b.append(WIDE[c] ?: c)
            if (cut) while (b.length > 1 && b.last() in END) b.setLength(b.length - 1)
            return b.toString()
        }
    }
}
