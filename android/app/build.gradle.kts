plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "ru.bz3x.assistant"
    compileSdk = 34
    // Классы машины (CarPropertyManager) берутся из библиотеки android.car самой магнитолы.
    useLibrary("android.car")

    defaultConfig {
        applicationId = "ru.bz3x.assistant"
        // Магнитола: Android 11 (API 30). Студия не принимает набор с minSdk выше 30.
        minSdk = 30
        targetSdk = 30
        // Версия задаётся здесь, а не номером сборки: студия сверяет versionCode с каталогом.
        versionCode = 12
        versionName = "1.0.12"
        // Машине нужен только arm64-v8a. Облачный двойник на x86_64 собирает себе APK
        // с TOY_ABIS=arm64-v8a,x86_64: код тот же, добавляется библиотека под его процессор.
        ndk { abiFilters += (System.getenv("TOY_ABIS") ?: "arm64-v8a").split(",") }
    }

    // Ключ подписи даёт сборка GitHub Actions (toy-android.yml): постоянный из секретов репозитория
    // или разовый. В репозиторий он не попадает.
    signingConfigs {
        create("release") {
            storeFile = System.getenv("TOY_KEYSTORE")?.let { file(it) }
            storePassword = System.getenv("TOY_KEYSTORE_PASS")
            keyAlias = System.getenv("TOY_KEY_ALIAS") ?: "toy"
            keyPassword = System.getenv("TOY_KEY_PASS") ?: System.getenv("TOY_KEYSTORE_PASS")
        }
    }
    buildTypes {
        release {
            isMinifyEnabled = false
            signingConfig = signingConfigs.getByName("release")
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions { jvmTarget = "17" }
    // Модели читаются прямо из APK: без сжатия они не распаковываются в память лишний раз.
    androidResources { noCompress += listOf("onnx", "wav") }
    packaging { jniLibs { useLegacyPackaging = false } }
    lint {
        checkReleaseBuilds = false
        abortOnError = false
    }
}

dependencies {
    testImplementation("junit:junit:4.13.2")
}
