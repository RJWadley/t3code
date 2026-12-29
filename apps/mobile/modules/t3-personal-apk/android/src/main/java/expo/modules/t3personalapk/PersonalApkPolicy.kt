package expo.modules.t3personalapk

const val PERSONAL_PACKAGE = "dev.rjwadley.t3code"

/** What the platform reports about an APK: the installed app, or a downloaded archive. */
data class ApkIdentity(
  val packageName: String,
  val versionCode: Long,
  /** SHA-256 hex digests of the current signing certificates. */
  val signerDigests: Set<String>
)

enum class ApkVerdict {
  /** Same package, same signing certificates, higher versionCode. */
  UPDATE,

  /** Genuine, but not newer than what is installed. */
  CURRENT,

  /** Not this app, or not signed by the certificates the installed app trusts. */
  MISMATCH
}

object PersonalApkPolicy {
  fun isPersonalPackage(packageName: String): Boolean = packageName == PERSONAL_PACKAGE

  fun evaluate(installed: ApkIdentity, candidate: ApkIdentity): ApkVerdict {
    if (!isPersonalPackage(installed.packageName)) return ApkVerdict.MISMATCH
    if (candidate.packageName != installed.packageName) return ApkVerdict.MISMATCH
    // An unsigned or unreadable installed app can never vouch for a download.
    if (installed.signerDigests.isEmpty() || candidate.signerDigests != installed.signerDigests) {
      return ApkVerdict.MISMATCH
    }
    return if (candidate.versionCode > installed.versionCode) ApkVerdict.UPDATE else ApkVerdict.CURRENT
  }
}
