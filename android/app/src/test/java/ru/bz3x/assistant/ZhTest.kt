package ru.bz3x.assistant

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File

class ZhTest {
    private val zh = Zh(
        sequenceOf(
            "设置\tНастройки", "蓝牙\tBluetooth", "已连接%s\tПодключено: %s", "是否删除“%1\$s”和%2\$d个文件？\tУдалить %2\$d файлов и «%1\$s»?",
            "公里\tкм", "剩余\tОсталось", "星期五\tпятница", "电量%d%%\tЗаряд %d%%", "取消授权\\n您还要继续吗？\tОтозвать разрешение\\nПродолжить?",
            "%s\tлюбое", "请稍候...\tПодождите", "空\t",
        ),
    )

    @Test fun exact() {
        assertEquals("Настройки", zh.tr("设置"))
        assertEquals("Настройки", zh.tr(" 设 置 "))
        assertEquals("Настройки:", zh.tr("设置："))
        assertEquals("Подождите", zh.tr("请稍候…"))
        assertEquals("Отозвать разрешение\nПродолжить?", zh.tr("取消授权\n您还要继续吗?"))
    }

    @Test fun forms() {
        assertEquals("Подключено: My Phone", zh.tr("已连接My Phone"))
        assertEquals("Подключено: Bluetooth", zh.tr("已连接 蓝牙"))
        assertEquals("Удалить 3 файлов и «a \$1 b»?", zh.tr("是否删除\"a \$1 b\"和3个文件?"))
        assertEquals("Заряд 80%", zh.tr("电量80%"))
    }

    @Test fun pieces() {
        assertEquals("Осталось 80 км", zh.tr("剩余80公里"))
        assertEquals("25 декабря пятница", zh.tr("12月25日 星期五"))
        assertEquals("Настройки\nBluetooth", zh.tr("设置\n蓝牙"))
        assertEquals("Включить: Bluetooth", zh.tr("开启蓝牙"))
        assertEquals("Выключить: Bluetooth: Настройки", zh.tr("关闭蓝牙：设置"))
    }

    /** Предупреждения машины: номер строки и место значка в квадратных скобках. */
    @Test fun numberedWarnings() {
        val z = Zh(sequenceOf("请重新插拔枪\tПереподключите зарядный пистолет", "图标常亮，请安全驾驶\tЗначок горит, будьте осторожны", "低压供电系统异常\tНеисправность питания"))
        assertEquals("1. Переподключите зарядный пистолет", z.tr("1、请重新插拔枪"))
        assertEquals("Неисправность питания\n1. Значок горит, будьте осторожны\n2. Переподключите зарядный пистолет", z.tr("低压供电系统异常\n1、图标 [ic_car_warn_a02_battery] 常亮，请安全驾驶\n2.请重新插拔枪"))
        assertEquals("Значок горит, будьте осторожны", z.tr("图标 \uFFFC 常亮，请安全驾驶"))
        assertNull(z.tr("1、未知"))
    }

    @Test fun unknownStaysChinese() {
        assertNull(zh.tr("张三"))
        assertNull(zh.tr("设置张三"))
        assertNull(zh.tr("开启张三"))
        assertNull(zh.tr("已连接张三"))
        assertNull(zh.tr("Settings"))
        assertNull(zh.tr("空"))
    }

    @Test fun meterList() {
        val lines = File("src/main/assets/meter-ru.tsv").readLines()
        assertTrue("строк ${lines.size}", lines.size > 250)
        for (l in lines) assertTrue(l, l.split('\t').let { it.size == 2 && Zh.has(it[0]) && !Zh.has(it[1]) && it[1].isNotBlank() })
    }

    /** Настоящий словарь: читается, в русской части нет иероглифов, подстановки на месте. */
    @Test fun realDictionary() {
        val file = File("src/main/assets/zh-ru.tsv")
        val lines = file.readLines()
        assertTrue("строк ${lines.size}", lines.size > 4000)
        val spec = Regex("%(\\d+\\$)?[-+0-9.,]*[sdf]")
        for ((i, line) in lines.withIndex()) {
            val p = line.split('\t')
            assertEquals("строка ${i + 1}", 2, p.size)
            assertTrue("строка ${i + 1}: иероглифы в переводе", !Zh.has(p[1]))
            assertTrue("строка ${i + 1}: лишняя подстановка", spec.findAll(p[1]).count() <= spec.findAll(p[0]).count())
        }
        val real = Zh(lines.asSequence())
        assertEquals("Настройки", real.tr("设置"))
        assertEquals("Закончится примерно: 25 декабря 2:30", real.tr("预计升级完成时间：12月25日 2:30"))
        assertEquals("Обновление займёт около 1 ч 20 мин", real.tr("本次升级预计需要：1小时20分钟"))
        assertEquals("3 января", real.tr("1月3日"))
        // Окна самого Android: русского в этой прошивке у них нет, а при установке приложений они появляются.
        assertEquals("Установить это приложение?", real.tr("要安装此应用吗？"))
        assertEquals("При использовании приложения", real.tr("仅在使用该应用时允许"))
        assertEquals("Приложения и уведомления", real.tr("应用和通知"))
        assertEquals("Скорость слишком большая, притормозите", real.tr("车速过快，请减速"))
        // Предупреждение центра сообщений и строка сервисного меню.
        assertEquals("1. Переподключите зарядный пистолет\n2. Смените зарядку", real.tr("1、请重新插拔枪\n2、尝试更换充电设备"))
        assertEquals("Перезагрузить систему?", real.tr("请确认是否要重启系统？"))
        val long = lines.map { it.substringBefore('\t').replace("\\n", "\n") }.filter { it.length > 600 }
        for (z in long) assertTrue(z.take(40), real.tr(z) != null)
        val t = System.nanoTime()
        repeat(200) { real.tr("没有这样的文字$it 张三") }
        assertTrue("200 незнакомых надписей дольше 3 с", System.nanoTime() - t < 3_000_000_000)
    }
}
