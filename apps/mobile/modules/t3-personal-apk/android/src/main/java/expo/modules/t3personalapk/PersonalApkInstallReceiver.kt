package expo.modules.t3personalapk

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInstaller
import android.os.Build

/** Receives PackageInstaller status. The user-confirmation screen only opens when this starts it. */
class PersonalApkInstallReceiver : BroadcastReceiver() {
  override fun onReceive(context: Context, intent: Intent) {
    val sessionId = intent.getIntExtra(PackageInstaller.EXTRA_SESSION_ID, -1)
    when (intent.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE)) {
      PackageInstaller.STATUS_PENDING_USER_ACTION -> {
        val confirmation = confirmationIntent(intent)
        val started = confirmation != null && try {
          context.startActivity(confirmation.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
          true
        } catch (_: android.content.ActivityNotFoundException) {
          false
        } catch (_: SecurityException) {
          false
        }
        PersonalApkInstallSignals.complete(sessionId, started)
      }
      else -> {
        // Success replaces this process; anything else (cancelled, blocked, invalid) ends the attempt.
        PersonalApkInstallSignals.complete(sessionId, false)
      }
    }
  }

  @Suppress("DEPRECATION")
  private fun confirmationIntent(intent: Intent): Intent? =
    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
      intent.getParcelableExtra(Intent.EXTRA_INTENT, Intent::class.java)
    } else {
      intent.getParcelableExtra(Intent.EXTRA_INTENT)
    }
}
