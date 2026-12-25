package ru.bz3x.assistant

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class InkTest {
    private fun rows(size: Int, from: Int, to: Int, value: Int = 700) = IntArray(size) { if (it in from..to) value else 0 }

    private fun hidden(rows: IntArray, line: Float) = Ink.hidden(rows, rows.max(), line)

    @Test fun visible() {
        assertFalse("обычная строка", hidden(rows(22, 3, 18), 22f))
        assertFalse("одна черта посередине", hidden(rows(22, 10, 11), 22f))
        assertFalse("бледная надпись выключенной кнопки", hidden(rows(22, 3, 18, 60), 22f))
        assertFalse("где буквы, неизвестно", hidden(rows(60, 25, 34), 0f))
        assertFalse("две строки", hidden(rows(44, 3, 40), 22f))
    }

    @Test fun covered() {
        assertTrue("под шапкой", hidden(rows(22, 0, -1), 22f))
        assertTrue("остался нижний край", hidden(rows(22, 17, 20), 22f))
        assertTrue("остался верхний край", hidden(rows(22, 0, 4), 22f))
        assertTrue("шум сжатия", hidden(rows(22, 3, 18, 12), 22f))
    }
}
