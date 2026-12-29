package expo.modules.t3personalapk

import android.content.Context
import java.io.File

/** App-private cache directory holding at most one in-flight download. */
class PersonalApkCache(context: Context) {
  private val directory = File(context.cacheDir, "personal-apk")

  /** Empties the directory, so a crash or cancelled install never leaves a stale APK behind. */
  fun reset(): File {
    directory.deleteRecursively()
    check(directory.mkdirs() || directory.isDirectory) { "The update cache is unavailable." }
    return directory
  }

  fun clear() {
    directory.deleteRecursively()
  }
}
