package ru.bz3x.assistant.cluster

import android.app.Activity
import android.graphics.Typeface
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.Gravity
import android.widget.LinearLayout
import android.widget.TextView
import ru.bz3x.assistant.VoiceService

/**
 * Экран для приборки: следующий манёвр навигатора крупно и состояние Той. Студия один раз открывает его на
 * дисплее приборки (модуль 2, сценарий A). Без маршрута экран показывает только состояние Той.
 */
class ClusterActivity : Activity() {
    private val ui = Handler(Looper.getMainLooper())
    private lateinit var main: TextView
    private lateinit var detail: TextView
    private lateinit var toy: TextView
    private val redraw: () -> Unit = { ui.post { draw() } }

    override fun onCreate(b: Bundle?) {
        super.onCreate(b)
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            setBackgroundColor(0xFF0B1013.toInt())
            setPadding(32, 24, 32, 24)
        }
        main = TextView(this).apply { textSize = 40f; setTextColor(0xFFE3EBEF.toInt()); setTypeface(typeface, Typeface.BOLD); gravity = Gravity.CENTER }
        detail = TextView(this).apply { textSize = 24f; setTextColor(0xFF8B9AA3.toInt()); gravity = Gravity.CENTER }
        toy = TextView(this).apply { textSize = 18f; setTextColor(0xFF4CC3C9.toInt()); gravity = Gravity.CENTER; setPadding(0, 24, 0, 0) }
        root.addView(main)
        root.addView(detail)
        root.addView(toy)
        setContentView(root)
    }

    override fun onResume() {
        super.onResume()
        Nav.listeners += redraw
        tick()
    }

    override fun onPause() {
        Nav.listeners -= redraw
        ui.removeCallbacksAndMessages(null)
        super.onPause()
    }

    private fun tick() {
        draw()
        ui.postDelayed({ tick() }, 1000)
    }

    private fun draw() {
        val fresh = System.currentTimeMillis() - Nav.at < 5 * 60_000 && Nav.main.isNotBlank()
        main.text = if (fresh) Nav.main else ""
        detail.text = if (fresh) Nav.detail else ""
        toy.text = "Той: " + VoiceService.state.title
    }
}
