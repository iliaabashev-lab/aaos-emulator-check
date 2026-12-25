package ru.bz3x.assistant

/**
 * Офлайн-роутер команд (ТЗ, раздел 6, уровень 1): короткие понятные команды выполняются без сети.
 * Фраза «сделай потише и поехали домой» делится на части; если хоть одна часть непонятна, вся фраза уходит в облако.
 */
object Router {
    sealed class Hit {
        class Do(val actions: List<Action>) : Hit()
        class Say(val text: String) : Hit()
        class Profile(val field: String, val value: String) : Hit()
        class Teach(val action: Action) : Hit()
        object TeachDone : Hit()
        object Cancel : Hit()
        /** «Той, выключись»: водитель выключает Тоя, включить его снова можно на экране Той. */
        object Off : Hit()
    }

    // «Научись включать обогрев руля»: глагол в неопределённой форме приводится к повелительной, как в обычной команде.
    private val imperative = listOf(
        "выключать" to "выключи", "включать" to "включи", "отключать" to "отключи", "открывать" to "открой",
        "закрывать" to "закрой", "делать" to "сделай", "ставить" to "поставь", "опускать" to "опусти",
        "поднимать" to "подними", "зажигать" to "зажги", "запускать" to "запусти", "переключать" to "переключи",
        "складывать" to "сложи", "раскладывать" to "разложи", "блокировать" to "заблокируй", "разблокировать" to "разблокируй",
        "запирать" to "запри", "отпирать" to "отопри", "убирать" to "убери", "показывать" to "покажи", "прибавлять" to "прибавь",
        "убавлять" to "убавь", "менять" to "поменяй", "включить" to "включи", "выключить" to "выключи", "открыть" to "открой",
        "закрыть" to "закрой", "сложить" to "сложи", "разложить" to "разложи", "поставить" to "поставь", "сделать" to "сделай",
        "опустить" to "опусти", "поднять" to "подними", "запустить" to "запусти", "переключить" to "переключи", "отключить" to "отключи",
    )

    // Слова, которые не меняют смысл выученной команды: «включи мне массаж» = «включи массаж».
    private val filler = setOf("мне", "нам", "ка", "давай", "той", "пожалуйста", "быстро", "сейчас")

    /** Фраза выученной команды: строчными, без знаков, как её сверяет облако (phrase в воркере). */
    fun phrase(x: String) = x.lowercase().replace('ё', 'е').replace(Regex("[^a-zа-я0-9 ]"), " ")
        .replace(Regex("\\s+"), " ").trim().take(60)

    // Сравнение по началам слов: «сложи зеркала» = «сложить зеркало».
    private fun stems(p: String) = phrase(p).split(' ').filter { it.isNotEmpty() && it !in filler }
        .map { w -> (imperative.firstOrNull { it.first == w }?.second ?: w).take(5) }

    private fun custom(t: String): String? {
        val list = CarUi.self?.custom() ?: return null
        val key = stems(t)
        return if (key.isEmpty()) null else list.firstOrNull { stems(it) == key }
    }

    private fun has(t: String, vararg re: String) = re.any { Regex(it).containsMatchIn(t) }

    fun parse(raw: String): Hit? {
        val t = raw.lowercase().replace('ё', 'е').replace(Regex("(пожалуйста|плиз|будь добр),?"), " ")
            .replace(Regex("\\s+"), " ").trim().trimEnd('.', '!', '?')
        if (t.isEmpty()) return null
        if (Regex("^(отмена|отмени|стоп|хватит|замолчи|не надо|ничего|молчи)$").matches(t)) return Hit.Cancel
        if (Regex("^(той,? )?(выключись|отключись|(выключи|отключи) (себя|тоя|голосового помощника|помощника))$").matches(t)) return Hit.Off
        if (Regex("^(готово|все|сохрани|запомнил)$").matches(t)) return Hit.TeachDone
        Regex("^(?:научись|выучи|научу тебя|учись)\\s+(.+)$").find(t)?.let { m ->
            // По словам целиком: в Java-регулярках  не видит границ кириллических слов.
            val c = m.groupValues[1].split(' ').joinToString(" ") { w -> imperative.firstOrNull { it.first == w }?.second ?: w }
            // Фраза, которой нет среди известных функций, учится как своя команда водителя: «научись складывать зеркала».
            val found = one(c)?.firstOrNull()?.takeIf { it.type != "custom" }
                ?: phrase(c).takeIf { it.length >= 3 }?.let { return Hit.Teach(Action("custom", it)) }
                ?: return Hit.Say("Не понял, что выучить. Скажите, например: научись включать обогрев руля.")
            // «Научись включать подогрев» без числа учится как «включить», чтобы выключение выучилось вместе с ним.
            val state = onOff(c)
            val act = if (found.value == null && state != null) Action(found.type, found.target, state, found.text) else found
            return Hit.Teach(act)
        }
        say(t)?.let { return Hit.Say(it) }
        profile(t)?.let { return it }
        if (t.split(' ').size > 14) return null
        val parts = t.split(Regex("\\s+(?:и|а потом|потом|затем)\\s+|,\\s*")).map { it.trim() }.filter { it.isNotEmpty() }
        val acts = mutableListOf<Action>()
        for (p in parts) acts += one(p) ?: return null
        return if (acts.isEmpty()) null else Hit.Do(acts.take(4))
    }

    private fun say(t: String): String? {
        if (has(t, "^(который час|сколько времени|сколько сейчас времени)")) {
            val c = java.util.Calendar.getInstance()
            val h = c.get(java.util.Calendar.HOUR_OF_DAY)
            val m = c.get(java.util.Calendar.MINUTE)
            return "$h " + Words.plural(h.toLong(), "час", "часа", "часов") + " $m " + Words.plural(m.toLong(), "минута", "минуты", "минут") + "."
        }
        if (has(t, "^(какое сегодня число|какое число|какой сегодня день|какая сегодня дата)")) {
            return "Сегодня " + java.text.SimpleDateFormat("EEEE, d MMMM", java.util.Locale("ru")).format(java.util.Date()) + "."
        }
        if (has(t, "^что ты (обо мне )?помнишь")) {
            val f = Prefs.facts()
            val home = if (Prefs.home.isNotBlank()) "Дом: ${Prefs.home}. " else ""
            val work = if (Prefs.work.isNotBlank()) "Работа: ${Prefs.work}. " else ""
            return (home + work + f.joinToString(". ")).ifBlank { "Пока ничего не запомнил." }
        }
        if (has(t, "^забудь вс[её]")) {
            Prefs.forgetFacts()
            return "Забыл всё, кроме адресов дома и работы."
        }
        return null
    }

    private fun profile(t: String): Hit? {
        Regex("^(?:запомни,?\\s*)?(?:мой )?(дом|адрес дома|домашний адрес)\\s*(?:—|-|:|это|находится)?\\s+(.{4,})$").find(t)?.let { return Hit.Profile("home", it.groupValues[2]) }
        Regex("^(?:запомни,?\\s*)?(?:моя )?(работа|адрес работы)\\s*(?:—|-|:|это|находится)?\\s+(.{4,})$").find(t)?.let { return Hit.Profile("work", it.groupValues[2]) }
        Regex("^(?:навигатор по умолчанию|всегда (?:веди|езжай) через)\\s+(.+)$").find(t)?.let {
            val n = if (has(it.groupValues[1], "2\\s?гис|два гис|дубль")) "2gis" else "yandex"
            return Hit.Profile("navigator", n)
        }
        Regex("^запомни,?\\s*(?:что\\s+)?(.{3,})$").find(t)?.let { return Hit.Profile("fact", it.groupValues[1]) }
        return null
    }

    private fun num(t: String) = Words.number(t)
    private fun onOff(t: String): Double? = when {
        has(t, "выключ|отключ|убери|выруби|погаси|закрой|останови") -> 0.0
        has(t, "включ|запусти|вруби|открой|зажги|поставь|сделай") -> 1.0
        else -> null
    }

    private fun one(t: String): List<Action>? {
        val n = num(t)
        Regex("^(?:позвони|набери|звони|вызови)\\s+(.+)$").find(t)?.let { return listOf(Action("call", text = it.groupValues[1])) }
        // Климат
        if (has(t, "теплее|потеплее|погорячее|прибавь тепл")) return listOf(Action("climate", "warmer", n ?: 1.0))
        if (has(t, "холоднее|похолоднее|прохладнее|попрохладнее|убавь тепл")) return listOf(Action("climate", "cooler", n ?: 1.0))
        if (has(t, "градус") && n != null && !has(t, "улиц|снаружи|за бортом|сколько|какая|какой")) {
            val zone = if (has(t, "пассажир")) "passenger" else if (has(t, "водител|мне")) "driver" else ""
            return listOf(Action("climate", "temp", n, zone))
        }
        if (has(t, "кондиционер|кондей|кондер")) return listOf(Action("climate", "ac", onOff(t) ?: 1.0))
        if (has(t, "(обогрев|подогрев) задн\\S* стекл")) return listOf(Action("climate", "rear_defrost", onOff(t) ?: 1.0))
        if (has(t, "синхрониз")) return listOf(Action("climate", "sync", onOff(t) ?: 1.0))
        if (has(t, "(дуй|обдув|дует|воздух) (в|на) (ноги|лицо|лобовое|стекло)")) {
            val feet = has(t, "ноги")
            val face = has(t, "лицо")
            val d = when { feet && face -> "face_feet"; feet -> "feet"; face -> "face"; else -> "windshield" }
            return listOf(Action("climate", "direction", text = d))
        }
        if (has(t, "вентиляц\\S* (сиден|кресл)|(сиден|кресл)\\S* вентиляц|охлажден\\S* (сиден|кресл)")) {
            val target = if (has(t, "пассажир")) "passenger" else "driver"
            return listOf(Action("seat_vent", target, if (onOff(t) == 0.0) 0.0 else n ?: 1.0))
        }
        if (has(t, "обдув|обогрев (лобового|стекла|стекол)|запотел")) return listOf(Action("climate", "defrost", onOff(t) ?: 1.0))
        if (has(t, "рециркуляц")) return listOf(Action("climate", "recirc", onOff(t) ?: 1.0))
        if (has(t, "очист(к|и) воздуха|ионизац")) return listOf(Action("climate", "purify", onOff(t) ?: 1.0))
        if (has(t, "вентилятор|обдув сильнее|обдув слабее")) {
            return when {
                n != null -> listOf(Action("climate", "fan", n))
                has(t, "сильнее|больше|быстрее|прибавь") -> listOf(Action("climate", "fan_up"))
                has(t, "слабее|меньше|тише|убавь") -> listOf(Action("climate", "fan_down"))
                else -> null
            }
        }
        if (has(t, "климат")) return when { has(t, "авто") -> listOf(Action("climate", "auto", 1.0)); onOff(t) == 0.0 -> listOf(Action("climate", "off")); onOff(t) == 1.0 -> listOf(Action("climate", "on")); else -> null }
        // Подогрев
        if (has(t, "подогрев|обогрев (рул|сиден|кресл)|греть сидень|грей сидень")) {
            val target = when { has(t, "рул") -> "wheel"; has(t, "пассажир") -> "passenger"; else -> "driver" }
            val v = if (onOff(t) == 0.0) 0.0 else n
            return listOf(Action("seat_heat", target, v))
        }
        // Громкость
        if (has(t, "^громче|сделай громче|погромче|прибавь (звук|громкость)")) return listOf(Action("volume", "up"))
        if (has(t, "^тише|сделай тише|потише|убавь (звук|громкость)")) return listOf(Action("volume", "down"))
        if (has(t, "выключи звук|без звука|убери звук")) return listOf(Action("volume", "mute"))
        if (has(t, "громкость") && n != null) return listOf(Action("volume", "set", n))
        // Медиа
        if (has(t, "^(пауза|поставь на паузу|останови музыку|стоп музыка)")) return listOf(Action("media", "pause"))
        if (has(t, "следующ|дальше|переключи (трек|песню)|другую песню")) return listOf(Action("media", "next"))
        if (has(t, "предыдущ|прошл(ую|ый) (песню|трек)")) return listOf(Action("media", "prev"))
        if (has(t, "^(продолжи|играй|включи музыку|продолжай)")) return listOf(Action("media", "play"))
        if (has(t, "^включи радио")) return listOf(Action("media", "source", text = "радио"))
        // Навигация
        if (has(t, "^(поехали |едем |вези |веди |маршрут )?(домой)$|^(поехали|едем|маршрут) домой")) return listOf(Action("navigate", nav(t), text = "дом"))
        if (has(t, "на работу")) return listOf(Action("navigate", nav(t), text = "работа"))
        Regex("^(?:поехали|едем|вези|веди|построй маршрут|маршрут|проложи маршрут)\\s+(?:до|в|на|к)\\s+(.+?)(?:\\s+через\\s+.+)?$").find(t)?.let { return listOf(Action("navigate", nav(t), text = it.groupValues[1])) }
        Regex("^(?:где )?(?:ближайш(?:ая|ий|ее|ую))\\s+(.+)$").find(t)?.let { return listOf(Action("places", text = it.groupValues[1])) }
        // Окна, багажник, сиденья
        if (has(t, "окн|стекл") && !has(t, "обдув|обогрев")) {
            val target = when { has(t, "водител|мо[её]") -> "driver"; has(t, "пассажир") -> "passenger"; has(t, "задн.* лев") -> "rear_left"; has(t, "задн.* прав") -> "rear_right"; has(t, "задн") -> "rear"; else -> "all" }
            val v = when { has(t, "приоткр|чуть|немного|щел") -> n ?: 20.0; has(t, "закрой|подними") -> 0.0; has(t, "открой|опусти") -> n ?: 100.0; else -> return null }
            return listOf(Action("window", target, v))
        }
        if (has(t, "багажник|пятую дверь|крышку багажника")) return onOff(t)?.let { listOf(Action("tailgate", if (it > 0) "open" else "close")) }
        if (has(t, "разложи сиден|сиденья в кровать|кровать")) return listOf(Action("seat", "flat", 1.0))
        Regex("(?:посадк[аеу]|положение сиденья|память сиденья)\\s*(\\d|один|два|три)").find(t)?.let { return listOf(Action("seat", "memory", num(it.groupValues[1]) ?: 1.0)) }
        // Зеркала, замки, шторка крыши, лючок зарядки
        if (has(t, "зеркал")) return when {
            has(t, "обогрев|подогрев|погрей") -> listOf(Action("mirrors", "heat", onOff(t) ?: 1.0))
            has(t, "разлож|раскр|отогн") -> listOf(Action("mirrors", "unfold"))
            has(t, "слож|сверн|прижм") -> listOf(Action("mirrors", "fold"))
            else -> null
        }
        if (has(t, "^(разблокируй|отопри|открой) (машину|двери)$|^разблокируй$")) return listOf(Action("lock", "unlock"))
        if (has(t, "^(заблокируй|запри|закрой) (машину|двери)$|^заблокируй$|на замок")) return listOf(Action("lock", "lock"))
        if (has(t, "шторк")) return when {
            has(t, "закр|задвин|опусти") -> listOf(Action("sunshade", "close"))
            has(t, "откр|отодвин|убери|подними") -> listOf(Action("sunshade", "open"))
            else -> null
        }
        if (has(t, "лючок|лючк")) return when { has(t, "закр") -> listOf(Action("charge_port", "close")); has(t, "откр") -> listOf(Action("charge_port", "open")); else -> null }
        // Свет и режимы
        if (has(t, "автоудержан|auto ?hold|автохолд")) return listOf(Action("drive", "hold", onOff(t) ?: 1.0))
        if (has(t, "подсветк")) {
            val color = Regex("(красн|син|зел[её]н|ж[её]лт|бел|фиолетов|оранжев|голуб|розов)\\S*").find(t)?.value
            return listOf(if (color != null) Action("lights", "color", 1.0, color) else Action("lights", "ambient", onOff(t) ?: 1.0))
        }
        if (has(t, "спорт")) return listOf(Action("drive", "sport", onOff(t) ?: 1.0))
        if (has(t, "эко(номичн)?\\b|экономный режим")) return listOf(Action("drive", "eco", 1.0))
        if (has(t, "нормальный режим|комфорт")) return listOf(Action("drive", "normal", 1.0))
        if (has(t, "рекуперац")) return listOf(Action("drive", "regen", when { has(t, "сильн|максим|больше") -> 2.0; has(t, "слаб|меньше|минимум") -> 0.0; else -> 1.0 }))
        if (has(t, "камер|круговой обзор|360")) return listOf(Action("camera", "360", onOff(t) ?: 1.0))
        if (has(t, "беспроводн|зарядк[уа] (для )?телефона|зарядку телефона")) return listOf(Action("charger", "phone", onOff(t) ?: 1.0))
        // Экран и связь
        if (has(t, "экран|яркост")) return when {
            has(t, "ярче|светлее|прибавь") -> listOf(Action("screen", "brighter"))
            has(t, "темнее|тусклее|убавь") -> listOf(Action("screen", "darker"))
            n != null -> listOf(Action("screen", "set", n))
            has(t, "выключи|погаси") -> listOf(Action("screen", "off"))
            else -> null
        }
        if (has(t, "блютуз|bluetooth|блютус")) return listOf(Action("connect", "bluetooth", onOff(t) ?: 1.0))
        if (has(t, "вай.?фай|wi.?fi|вайфай")) return listOf(Action("connect", "wifi", onOff(t) ?: 1.0))
        if (has(t, "точк[уа] доступа|раздай интернет|раздачу")) return listOf(Action("connect", "hotspot", onOff(t) ?: 1.0))
        // Приложения
        Regex("^(?:открой|запусти|включи приложение)\\s+(.+)$").find(t)?.let { return listOf(Action("app", text = it.groupValues[1])) }
        // Статус машины
        if (has(t, "сколько (заряда|процентов)|какой заряд|заряд батаре")) return listOf(Action("car_status", text = "заряд"))
        if (has(t, "запас хода|на сколько (хватит|километров)|сколько проед")) return listOf(Action("car_status", text = "запас хода"))
        if (has(t, "давлени.* шин|шины")) return listOf(Action("car_status", text = "давление в шинах"))
        // Погода
        if (has(t, "^(какая )?погода")) {
            val days = when { has(t, "послезавтра") -> 2.0; has(t, "завтра") -> 1.0; else -> 0.0 }
            val city = Regex("\\bв\\s+([а-я-]{3,})").find(t)?.groupValues?.get(1)?.takeIf { !has(it, "^(городе|выходные)") } ?: ""
            return listOf(Action("weather", value = days, text = city))
        }
        // Команды, которым водитель научил Тою сам.
        custom(t)?.let { return listOf(Action("custom", it)) }
        return null
    }

    private fun nav(t: String) = when {
        has(t, "2\\s?гис|два гис|дубль гис|2gis") -> "2gis"
        has(t, "яндекс") -> "yandex"
        else -> ""
    }
}
