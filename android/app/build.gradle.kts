plugins {
  alias(libs.plugins.android.application)
  alias(libs.plugins.compose.compiler)
}

android {
  namespace = "org.longhaul.android"
  compileSdk = 36
  defaultConfig {
    applicationId = "org.longhaul.android"
    minSdk = 28
    targetSdk = 36
    versionCode = 10
    versionName = "0.6.1"
  }
  // Release signing comes from the environment (android/scripts/release.py reads the key from Azure Key Vault).
  val releaseKeystore = System.getenv("LH_KEYSTORE")
  signingConfigs {
    if (releaseKeystore != null) {
      create("release") {
        storeFile = file(releaseKeystore)
        storePassword = System.getenv("LH_KEYSTORE_PASSWORD")
        keyAlias = "long-haul"
        keyPassword = System.getenv("LH_KEYSTORE_PASSWORD")
      }
    }
  }
  buildTypes {
    release {
      if (releaseKeystore != null) signingConfig = signingConfigs.getByName("release")
    }
  }
  compileOptions {
    sourceCompatibility = JavaVersion.VERSION_17
    targetCompatibility = JavaVersion.VERSION_17
  }
  buildFeatures {
    compose = true
    aidl = false
    buildConfig = true
    shaders = false
  }

  packaging {
    resources {
      excludes += "/META-INF/{AL2.0,LGPL2.1}"
    }
  }
}

kotlin {
  jvmToolchain(17)
}

// Mermaid's browser script comes out of its published package at build time rather than being committed here.
val mermaidPackage = configurations.create("mermaidPackage") { isTransitive = false }

abstract class MermaidAssets @Inject constructor(
  private val files: FileSystemOperations, private val archives: ArchiveOperations,
) : DefaultTask() {
  @get:InputFiles abstract val source: ConfigurableFileCollection
  @get:OutputDirectory abstract val output: DirectoryProperty

  @TaskAction fun unpack() {
    files.sync {
      from(archives.zipTree(source.singleFile)) {
        include("**/dist/mermaid.min.js", "**/LICENSE")
        eachFile { path = "mermaid/$name" }
        includeEmptyDirs = false
      }
      into(output)
    }
  }
}

androidComponents {
  onVariants { variant ->
    val unpack = tasks.register<MermaidAssets>("${variant.name}MermaidAssets") { source.from(mermaidPackage) }
    variant.sources.assets?.addGeneratedSourceDirectory(unpack, MermaidAssets::output)
  }
}

dependencies {
  mermaidPackage(variantOf(libs.mermaid) { artifactType("jar") })

  implementation(libs.commonmark)
  implementation(libs.commonmark.autolink)
  implementation(libs.commonmark.strikethrough)
  implementation(libs.commonmark.tables)
  implementation(libs.commonmark.tasks)

  val composeBom = platform(libs.androidx.compose.bom)
  implementation(composeBom)
  androidTestImplementation(composeBom)

  // Core Android dependencies
  implementation(libs.androidx.core.ktx)
  implementation(libs.androidx.lifecycle.runtime.ktx)
  implementation(libs.androidx.activity.compose)

  // Arch Components
  implementation(libs.androidx.lifecycle.runtime.compose)
  implementation(libs.androidx.lifecycle.viewmodel.compose)

  // Compose
  implementation(libs.androidx.compose.ui)
  implementation(libs.androidx.compose.ui.tooling.preview)
  implementation(libs.androidx.compose.material3)
  // Tooling
  debugImplementation(libs.androidx.compose.ui.tooling)
  // Instrumented tests
  androidTestImplementation(libs.androidx.compose.ui.test.junit4)
  debugImplementation(libs.androidx.compose.ui.test.manifest)

  // Local tests: jUnit, coroutines, Android runner
  testImplementation(libs.junit)
  testImplementation(libs.kotlinx.coroutines.test)

  // Instrumented tests: jUnit rules and runners
  androidTestImplementation(libs.androidx.test.core)
  androidTestImplementation(libs.androidx.test.ext.junit)
  androidTestImplementation(libs.androidx.test.runner)
  androidTestImplementation(libs.androidx.test.espresso.core)

  testImplementation(libs.json)
}
