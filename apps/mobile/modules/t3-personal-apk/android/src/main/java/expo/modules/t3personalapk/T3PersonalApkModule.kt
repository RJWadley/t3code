package expo.modules.t3personalapk

import expo.modules.kotlin.functions.Coroutine
import expo.modules.kotlin.modules.Module
import expo.modules.kotlin.modules.ModuleDefinition
import java.util.concurrent.atomic.AtomicBoolean
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext

class T3PersonalApkModule : Module() {
  private val running = AtomicBoolean(false)

  override fun definition() = ModuleDefinition {
    Name("T3PersonalApk")

    Function("isPersonalApk") {
      appContext.reactContext?.packageName?.let(PersonalApkPolicy::isPersonalPackage) ?: false
    }

    AsyncFunction("install").Coroutine { url: String ->
      val context = appContext.reactContext
      // One install at a time; a second tap while one is in flight does nothing.
      if (context == null || !running.compareAndSet(false, true)) {
        InstallOutcome.UNAVAILABLE.value
      } else {
        try {
          withContext(Dispatchers.IO) { PersonalApkUpdater(context).run(url).value }
        } finally {
          running.set(false)
        }
      }
    }
  }
}
