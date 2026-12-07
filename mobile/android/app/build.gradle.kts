plugins { id("com.android.application") }

android {
    namespace = "com.lebanonmarketcenter.bierpflex"
    compileSdk = 36

    defaultConfig {
        applicationId = "com.lebanonmarketcenter.bierpflex"
        minSdk = 24
        targetSdk = 36
        versionCode = 1393
        versionName = "1.3.93"
        buildConfigField("String", "APP_URL", "\"https://erpflex-production.up.railway.app\"")
    }
    buildFeatures { buildConfig = true }
}
