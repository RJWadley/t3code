package expo.modules.t3personalapk

import android.content.Context
import android.content.pm.PackageInfo
import android.content.pm.PackageManager
import android.content.pm.Signature
import android.os.Build
import java.io.File
import java.security.MessageDigest

/** Reads package identity through the platform parser, which also verifies the archive's signature block. */
object ApkIdentityReader {
  fun installed(context: Context): ApkIdentity? {
    val info = try {
      context.packageManager.getPackageInfo(context.packageName, signingFlags())
    } catch (_: PackageManager.NameNotFoundException) {
      return null
    }
    return identity(info)
  }

  fun archive(context: Context, apk: File): ApkIdentity? {
    val info = context.packageManager.getPackageArchiveInfo(apk.path, signingFlags()) ?: return null
    return identity(info)
  }

  @Suppress("DEPRECATION")
  private fun signingFlags(): Int =
    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
      PackageManager.GET_SIGNING_CERTIFICATES
    } else {
      PackageManager.GET_SIGNATURES
    }

  @Suppress("DEPRECATION")
  private fun identity(info: PackageInfo): ApkIdentity? {
    val signatures: Array<Signature>? =
      if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
        info.signingInfo?.apkContentsSigners
      } else {
        info.signatures
      }
    val versionCode =
      if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) info.longVersionCode else info.versionCode.toLong()
    return ApkIdentity(
      packageName = info.packageName ?: return null,
      versionCode = versionCode,
      signerDigests = signatures.orEmpty().map { sha256Hex(it.toByteArray()) }.toSet()
    )
  }

  private fun sha256Hex(bytes: ByteArray): String =
    MessageDigest.getInstance("SHA-256").digest(bytes).joinToString("") { "%02x".format(it) }
}
