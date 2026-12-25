package ru.bz3x.assistant

import android.app.Activity
import android.content.Intent

/**
 * Экран Той, который не остаётся в «недавних». На bZ3X заводская служба com.gxa.car.procmanagement перебирает недавние
 * окна и принудительно останавливает чужие приложения, с которых водитель ушёл. Остановленный так Той теряет службу
 * CarUi, а с ней перевод экрана, и сам больше не запускается. Поэтому экран закрывается вместе со своей задачей,
 * как только его не видно.
 */
abstract class ToyScreen : Activity() {
    /** Открыт системный вопрос о правах: экран под ним закрывать нельзя, иначе пропадёт и вопрос. */
    private var asking = false

    protected fun ask(vararg permissions: String) {
        asking = true
        requestPermissions(permissions, 1)
    }

    override fun onRequestPermissionsResult(code: Int, permissions: Array<out String>, results: IntArray) {
        super.onRequestPermissionsResult(code, permissions, results)
        asking = false
    }

    /** Чужой экран открывается в своей задаче: в задаче Той он закрылся бы вместе с Тоем. */
    protected fun go(i: Intent) = startActivity(i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))

    override fun finish() = finishAndRemoveTask()

    override fun onStop() {
        super.onStop()
        if (!isChangingConfigurations && !asking) finishAndRemoveTask()
    }
}
