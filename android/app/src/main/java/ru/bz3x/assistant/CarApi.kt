package ru.bz3x.assistant

import android.car.Car
import android.car.VehiclePropertyIds
import android.car.hardware.property.CarPropertyManager
import android.content.Context
import android.content.pm.PackageManager

/**
 * Прямой доступ к машине через CarPropertyManager (путь C в docs/FUNCTIONS.md). Чтение скорости и заряда машина
 * обычно разрешает; управление климатом, окнами и сиденьями — только при выданных правах. Без прав каждый метод
 * возвращает null или false, и Той переходит к кнопкам родных экранов.
 */
class CarApi(private val ctx: Context) {
    private var car: Car? = null
    private var pm: CarPropertyManager? = null
    val connected get() = pm != null

    fun connect() {
        try {
            if (!ctx.packageManager.hasSystemFeature(PackageManager.FEATURE_AUTOMOTIVE)) return
            car = Car.createCar(ctx)
            pm = car?.getCarManager(Car.PROPERTY_SERVICE) as? CarPropertyManager
            Journal.w("car", "CarPropertyManager: ${pm != null}")
        } catch (t: Throwable) {
            Journal.w("car", "машина недоступна: $t")
        }
    }

    fun close() {
        pm = null
        try {
            car?.disconnect()
        } catch (_: Throwable) {
        }
        car = null
    }

    fun can(perm: String) = ctx.checkSelfPermission(perm) == PackageManager.PERMISSION_GRANTED

    private fun value(prop: Int, area: Int = 0): Any? = try {
        pm?.getProperty<Any>(prop, area)?.value
    } catch (_: Throwable) {
        null
    }

    fun areas(prop: Int): IntArray = try {
        pm?.getCarPropertyConfig(prop)?.areaIds ?: IntArray(0)
    } catch (_: Throwable) {
        IntArray(0)
    }

    private fun set(prop: Int, area: Int, v: Any): Boolean = try {
        val m = pm ?: throw IllegalStateException("нет машины")
        when (v) {
            is Float -> m.setProperty(Float::class.javaObjectType, prop, area, v)
            is Int -> m.setProperty(Int::class.javaObjectType, prop, area, v)
            is Boolean -> m.setProperty(Boolean::class.javaObjectType, prop, area, v)
            else -> throw IllegalArgumentException("тип ${v.javaClass}")
        }
        true
    } catch (t: Throwable) {
        Journal.w("car", "запись $prop/$area: $t")
        false
    }

    private fun setAll(prop: Int, v: Any, pick: (Int) -> Boolean = { true }): Boolean {
        val list = areas(prop).filter(pick).ifEmpty { if (areas(prop).isEmpty()) listOf(0) else emptyList() }
        return list.isNotEmpty() && list.map { set(prop, it, v) }.all { it }
    }

    /** км/ч или null, если машина не отдаёт скорость. */
    fun speed(): Float? = (value(VehiclePropertyIds.PERF_VEHICLE_SPEED) as? Float)?.let { it * 3.6f }

    /** Стоит на месте: селектор в P или скорость меньше 1 км/ч. null — машина не говорит. */
    fun parked(): Boolean? {
        val gear = value(VehiclePropertyIds.GEAR_SELECTION) as? Int ?: value(VehiclePropertyIds.CURRENT_GEAR) as? Int
        if (gear == GEAR_PARK) return true
        val s = speed() ?: return if (gear != null) false else null
        return s < 1f
    }

    fun battery(): Int? {
        val now = value(VehiclePropertyIds.EV_BATTERY_LEVEL) as? Float ?: return null
        val cap = value(VehiclePropertyIds.INFO_EV_BATTERY_CAPACITY) as? Float ?: return null
        return if (cap > 0) (now / cap * 100).toInt().coerceIn(0, 100) else null
    }

    fun rangeKm(): Int? = (value(VehiclePropertyIds.RANGE_REMAINING) as? Float)?.let { (it / 1000).toInt() }
    fun outside(): Float? = value(VehiclePropertyIds.ENV_OUTSIDE_TEMPERATURE) as? Float

    /** Давление в шинах, бар, по колёсам. */
    fun tires(): List<Float> = areas(VehiclePropertyIds.TIRE_PRESSURE).toList().mapNotNull { (value(VehiclePropertyIds.TIRE_PRESSURE, it) as? Float)?.div(100f) }

    fun cabinSet(): Float? = areas(VehiclePropertyIds.HVAC_TEMPERATURE_SET).firstOrNull()?.let { value(VehiclePropertyIds.HVAC_TEMPERATURE_SET, it) as? Float }

    // Зоны сидений Android: 0x0001 — первый ряд слева (водитель при левом руле), 0x0004 — первый ряд справа.
    private fun zone(target: String): (Int) -> Boolean = when (target) {
        "driver" -> { a -> a and 0x0001 != 0 }
        "passenger" -> { a -> a and 0x0004 != 0 }
        else -> { _ -> true }
    }

    /** Климат напрямую. true — машина приняла команду. */
    fun climate(target: String, value: Double?, zone: String = ""): Boolean {
        if (pm == null || !can(CLIMATE)) return false
        val v = value
        return when (target) {
            "temp" -> v != null && setAll(VehiclePropertyIds.HVAC_TEMPERATURE_SET, v.toFloat(), zone(zone))
            "warmer", "cooler" -> {
                val cur = cabinSet() ?: return false
                val d = (v ?: 1.0).toFloat() * if (target == "warmer") 1 else -1
                setAll(VehiclePropertyIds.HVAC_TEMPERATURE_SET, cur + d, zone(zone))
            }
            "ac" -> setAll(VehiclePropertyIds.HVAC_AC_ON, (v ?: 1.0) > 0)
            "auto" -> setAll(VehiclePropertyIds.HVAC_AUTO_ON, (v ?: 1.0) > 0)
            "defrost" -> setAll(VehiclePropertyIds.HVAC_DEFROSTER, (v ?: 1.0) > 0)
            "recirc" -> setAll(VehiclePropertyIds.HVAC_RECIRC_ON, (v ?: 1.0) > 0)
            "on", "off" -> setAll(VehiclePropertyIds.HVAC_POWER_ON, target == "on")
            "fan" -> v != null && setAll(VehiclePropertyIds.HVAC_FAN_SPEED, v.toInt())
            "fan_up", "fan_down" -> {
                val a = areas(VehiclePropertyIds.HVAC_FAN_SPEED).firstOrNull() ?: 0
                val cur = value(VehiclePropertyIds.HVAC_FAN_SPEED, a) as? Int ?: return false
                set(VehiclePropertyIds.HVAC_FAN_SPEED, a, cur + if (target == "fan_up") 1 else -1)
            }
            else -> false
        }
    }

    fun seatHeat(target: String, level: Int): Boolean {
        if (pm == null || !can(CLIMATE)) return false
        return if (target == "wheel") setAll(VehiclePropertyIds.HVAC_STEERING_WHEEL_HEAT, level)
        else setAll(VehiclePropertyIds.HVAC_SEAT_TEMPERATURE, level, zone(target))
    }

    /** Окно: процент открытия 0–100 переводится в диапазон машины. */
    fun window(target: String, percent: Int): Boolean {
        if (pm == null || !can("android.car.permission.CONTROL_CAR_WINDOWS")) return false
        val prop = VehiclePropertyIds.WINDOW_POS
        val cfg = try { pm?.getCarPropertyConfig(prop) } catch (_: Throwable) { null } ?: return false
        val pick: (Int) -> Boolean = when (target) {
            "driver" -> { a -> a and 0x0010 != 0 }
            "passenger" -> { a -> a and 0x0040 != 0 }
            "rear_left" -> { a -> a and 0x0100 != 0 }
            "rear_right" -> { a -> a and 0x0400 != 0 }
            "rear" -> { a -> a and 0x0500 != 0 }
            else -> { a -> a and 0x0550 != 0 }
        }
        val list = cfg.areaIds.filter(pick)
        if (list.isEmpty()) return false
        return list.map { a ->
            val min = (cfg.getMinValue(a) as? Int) ?: 0
            val max = (cfg.getMaxValue(a) as? Int) ?: 100
            set(prop, a, min + (max - min) * percent.coerceIn(0, 100) / 100)
        }.all { it }
    }

    companion object {
        const val CLIMATE = "android.car.permission.CONTROL_CAR_CLIMATE"
        const val GEAR_PARK = 0x0004
    }
}
