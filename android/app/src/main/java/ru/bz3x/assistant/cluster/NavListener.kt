package ru.bz3x.assistant.cluster

import android.app.Notification
import android.service.notification.NotificationListenerService
import android.service.notification.StatusBarNotification
import java.util.concurrent.CopyOnWriteArrayList

/** Подсказки навигатора из его уведомления: манёвр и расстояние для экрана на приборке. */
class NavListener : NotificationListenerService() {
    override fun onNotificationPosted(sbn: StatusBarNotification) {
        if (sbn.packageName !in NAV) return
        val ex = sbn.notification.extras
        val title = ex.getCharSequence(Notification.EXTRA_TITLE)?.toString().orEmpty()
        val body = ex.getCharSequence(Notification.EXTRA_TEXT)?.toString().orEmpty()
        val sub = ex.getCharSequence(Notification.EXTRA_SUB_TEXT)?.toString().orEmpty()
        Nav.update(title, listOf(body, sub).filter { it.isNotBlank() }.joinToString(" · "), sbn.packageName)
    }

    override fun onNotificationRemoved(sbn: StatusBarNotification) {
        if (sbn.packageName in NAV) Nav.update("", "", "")
    }

    companion object {
        val NAV = setOf("ru.yandex.yandexnavi", "ru.dublgis.dgismobile", "ru.yandex.yandexmaps")
    }
}

object Nav {
    @Volatile var main = ""
    @Volatile var detail = ""
    @Volatile var app = ""
    @Volatile var at = 0L
    val listeners = CopyOnWriteArrayList<() -> Unit>()

    fun update(m: String, d: String, a: String) {
        main = m
        detail = d
        app = a
        at = System.currentTimeMillis()
        listeners.forEach { it() }
    }
}
