package ru.bz3x.assistant

import android.graphics.Typeface
import android.os.Bundle
import android.view.View
import android.view.ViewGroup
import android.widget.BaseAdapter
import android.widget.LinearLayout
import android.widget.ListView
import android.widget.TextView

/**
 * Что пишет приборка: китайское предупреждение и его перевод. Приборку рисует отдельная система, приложения её не
 * видят и не меняют, поэтому перевод водитель смотрит здесь. Список взят из программы приборки.
 */
class MeterActivity : ToyScreen() {
    override fun onCreate(b: Bundle?) {
        super.onCreate(b)
        val rows = try {
            assets.open("meter-ru.tsv").bufferedReader().readLines().map { it.split('\t') }.filter { it.size == 2 }
        } catch (t: Throwable) {
            emptyList()
        }
        val pad = (24 * resources.displayMetrics.density).toInt()
        val list = ListView(this).apply {
            setBackgroundColor(0xFF12171C.toInt())
            divider = null
            setPadding(pad, pad / 2, pad, pad)
            clipToPadding = false
            isFastScrollEnabled = true
            addHeaderView(text(30f, 0xFFF1F3F5.toInt()).apply {
                this.text = "Что пишет приборка"
                setTypeface(typeface, Typeface.BOLD)
            }, null, false)
            addHeaderView(text(16f, 0xFF9FB0BC.toInt()).apply {
                this.text = "Найдите надпись по первым иероглифам. Смотрите список на стоянке."
            }, null, false)
        }
        list.adapter = object : BaseAdapter() {
            override fun getCount() = rows.size
            override fun getItem(i: Int) = rows[i]
            override fun getItemId(i: Int) = i.toLong()
            override fun getView(i: Int, old: View?, parent: ViewGroup?): View {
                val row = old as? LinearLayout ?: LinearLayout(this@MeterActivity).apply {
                    orientation = LinearLayout.HORIZONTAL
                    setPadding(0, pad / 3, 0, pad / 3)
                    addView(text(22f, 0xFFF1F3F5.toInt()), LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
                    addView(text(20f, 0xFFBFE3D0.toInt()), LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
                }
                (row.getChildAt(0) as TextView).text = rows[i][0].replace("\\n", "\n")
                (row.getChildAt(1) as TextView).text = rows[i][1].replace("\\n", "\n")
                return row
            }
        }
        setContentView(list)
    }

    private fun text(size: Float, color: Int) = TextView(this).apply {
        textSize = size
        setTextColor(color)
        setLineSpacing(0f, 1.2f)
        setPadding(0, 0, (16 * resources.displayMetrics.density).toInt(), 0)
    }
}
