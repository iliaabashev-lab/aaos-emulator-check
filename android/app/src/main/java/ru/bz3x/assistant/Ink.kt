package ru.bz3x.assistant

/** Видна ли надпись на снимке экрана. Чистый Kotlin без Android: проверяется обычным тестом (InkTest). */
object Ink {
    /** Меньше этой суммы отличий по трём цветам глаз надписи не видит. */
    private const val SEEN = 36

    /**
     * rows: отличие самой заметной точки от фона в каждой строке точек; most: наибольшее из них; line: высота строки
     * текста в тех же строках точек или 0, если неизвестна. Скрытой считается надпись, которой на снимке нет или от
     * которой видна меньшая часть: строка списка, ушедшая под шапку.
     */
    fun hidden(rows: IntArray, most: Int, line: Float): Boolean {
        if (most < SEEN) return true
        if (line <= 0) return false
        val seen = maxOf(SEEN, most / 3)
        val top = rows.indexOfFirst { it >= seen }
        val bottom = rows.indexOfLast { it >= seen }
        // Один иероглиф «一» это черта посередине: она тоньше, но стоит не у края строки.
        if (top > line * 0.3f && bottom < rows.size - line * 0.3f) return false
        return bottom - top + 1 < line * 0.35f
    }
}
