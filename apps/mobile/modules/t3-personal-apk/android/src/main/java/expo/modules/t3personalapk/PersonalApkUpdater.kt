package expo.modules.t3personalapk

import android.Manifest
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.provider.Settings
import java.io.IOException

enum class InstallOutcome(val value: String) {
  PROMPTED("prompted"),
  CURRENT("current"),
  UNAVAILABLE("unavailable"),
  PERMISSION("permission")
}

/**
 * Download, verify, then hand the APK to the system installer for the user to confirm.
 * The update is only offered after the downloaded archive proves to be this app, signed by the same
 * certificates, with a higher versionCode.
 */
class PersonalApkUpdater(private val context: Context) {
  fun run(url: String): InstallOutcome {
    if (!PersonalApkPolicy.isPersonalPackage(context.packageName) || !declaresInstallPermission()) {
      return InstallOutcome.UNAVAILABLE
    }
    val cache = PersonalApkCache(context)
    return try {
      val directory = cache.reset()
      val apk = (PersonalApkDownloader.download(url, directory) as? DownloadResult.Downloaded)?.file
        ?: return InstallOutcome.UNAVAILABLE
      val installed = ApkIdentityReader.installed(context) ?: return InstallOutcome.UNAVAILABLE
      val candidate = ApkIdentityReader.archive(context, apk) ?: return InstallOutcome.UNAVAILABLE
      when (PersonalApkPolicy.evaluate(installed, candidate)) {
        ApkVerdict.MISMATCH -> InstallOutcome.UNAVAILABLE
        ApkVerdict.CURRENT -> InstallOutcome.CURRENT
        ApkVerdict.UPDATE -> offer(apk)
      }
    } catch (_: IOException) {
      InstallOutcome.UNAVAILABLE
    } catch (_: SecurityException) {
      InstallOutcome.UNAVAILABLE
    } finally {
      // The installer session holds its own copy once committed.
      cache.clear()
    }
  }

  private fun offer(apk: java.io.File): InstallOutcome {
    if (!canInstallPackages()) {
      openUnknownSourcesSettings()
      return InstallOutcome.PERMISSION
    }
    return if (PersonalApkInstaller.commitAndAwaitPrompt(context, apk)) {
      InstallOutcome.PROMPTED
    } else {
      InstallOutcome.UNAVAILABLE
    }
  }

  @Suppress("DEPRECATION")
  private fun declaresInstallPermission(): Boolean {
    val info = try {
      context.packageManager.getPackageInfo(context.packageName, PackageManager.GET_PERMISSIONS)
    } catch (_: PackageManager.NameNotFoundException) {
      return false
    }
    return info.requestedPermissions.orEmpty().contains(Manifest.permission.REQUEST_INSTALL_PACKAGES)
  }

  @Suppress("DEPRECATION")
  private fun canInstallPackages(): Boolean =
    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
      context.packageManager.canRequestPackageInstalls()
    } else {
      Settings.Secure.getInt(context.contentResolver, Settings.Secure.INSTALL_NON_MARKET_APPS, 0) == 1
    }

  /** The user grants "install unknown apps" for this app themselves; Android offers no way to do it silently. */
  private fun openUnknownSourcesSettings() {
    val intent = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
      Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:${context.packageName}"))
    } else {
      Intent(Settings.ACTION_SECURITY_SETTINGS)
    }
    try {
      context.startActivity(intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
    } catch (_: android.content.ActivityNotFoundException) {
      // The result still tells the caller what is missing.
    }
  }
}
