package expo.modules.t3personalapk

import android.content.Context
import android.content.Intent
import android.content.pm.PackageInstaller
import java.io.ByteArrayInputStream
import java.io.File
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [24, 36], manifest = Config.NONE)
class PersonalApkTest {
  private val certificate = setOf("aa")
  private val installed = ApkIdentity(PERSONAL_PACKAGE, 10, certificate)

  @Test
  fun offersANewerBuildSignedByTheInstalledCertificate() {
    assertEquals(ApkVerdict.UPDATE, PersonalApkPolicy.evaluate(installed, installed.copy(versionCode = 11)))
  }

  @Test
  fun reportsCurrentForTheSameOrAnOlderVersion() {
    assertEquals(ApkVerdict.CURRENT, PersonalApkPolicy.evaluate(installed, installed))
    assertEquals(ApkVerdict.CURRENT, PersonalApkPolicy.evaluate(installed, installed.copy(versionCode = 9)))
  }

  @Test
  fun rejectsADifferentSigningCertificateEvenWhenNewer() {
    val forged = installed.copy(versionCode = 99, signerDigests = setOf("bb"))
    assertEquals(ApkVerdict.MISMATCH, PersonalApkPolicy.evaluate(installed, forged))
    val extraSigner = installed.copy(versionCode = 99, signerDigests = certificate + "bb")
    assertEquals(ApkVerdict.MISMATCH, PersonalApkPolicy.evaluate(installed, extraSigner))
  }

  @Test
  fun rejectsADifferentPackage() {
    val other = installed.copy(packageName = "com.t3tools.t3code", versionCode = 99)
    assertEquals(ApkVerdict.MISMATCH, PersonalApkPolicy.evaluate(installed, other))
  }

  @Test
  fun neverTrustsAnUnsignedOrNonPersonalInstalledApp() {
    val unsigned = installed.copy(signerDigests = emptySet())
    assertEquals(ApkVerdict.MISMATCH, PersonalApkPolicy.evaluate(unsigned, unsigned.copy(versionCode = 11)))
    val production = installed.copy(packageName = "com.t3tools.t3code")
    assertEquals(
      ApkVerdict.MISMATCH,
      PersonalApkPolicy.evaluate(production, production.copy(versionCode = 11))
    )
  }

  @Test
  fun cacheResetRemovesLeftoversAndClearRemovesTheDirectory() {
    val context = RuntimeEnvironment.getApplication()
    val cache = PersonalApkCache(context)
    File(cache.reset(), "update.apk").writeText("stale")

    val directory = cache.reset()

    assertTrue(directory.isDirectory)
    assertEquals(0, directory.listFiles()?.size)
    cache.clear()
    assertFalse(directory.exists())
  }

  @Test
  fun downloaderRefusesNonHttpsUrls() {
    val directory = PersonalApkCache(RuntimeEnvironment.getApplication()).reset()
    val url = "http://github.com/RJWadley/t3code/releases/latest/download/t3-personal.apk"
    assertEquals(DownloadResult.Failed, PersonalApkDownloader.download(url, directory))
    assertEquals(0, directory.listFiles()?.size)
  }

  @Test
  fun updaterIsUnavailableOutsideThePersonalPackage() {
    // The Robolectric application is not dev.rjwadley.t3code.
    val context: Context = RuntimeEnvironment.getApplication()
    assertEquals(InstallOutcome.UNAVAILABLE, PersonalApkUpdater(context).run("https://example.invalid/a.apk"))
  }

  @Test
  fun receiverStartsTheConfirmationAndReportsItAsPrompted() {
    val context = RuntimeEnvironment.getApplication()
    val prompted = PersonalApkInstallSignals.expect(7)
    val confirmation = Intent("android.content.pm.action.CONFIRM_INSTALL")
    val status = Intent(PersonalApkInstaller.ACTION_INSTALL_STATUS)
      .putExtra(PackageInstaller.EXTRA_SESSION_ID, 7)
      .putExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_PENDING_USER_ACTION)
      .putExtra(Intent.EXTRA_INTENT, confirmation)

    PersonalApkInstallReceiver().onReceive(context, status)

    assertTrue(prompted.isDone && prompted.get())
    assertEquals(
      "android.content.pm.action.CONFIRM_INSTALL",
      shadowOf(context).nextStartedActivity?.action
    )
  }

  @Test
  fun receiverReportsFailureWithoutOpeningAnything() {
    val context = RuntimeEnvironment.getApplication()
    val prompted = PersonalApkInstallSignals.expect(8)
    val status = Intent(PersonalApkInstaller.ACTION_INSTALL_STATUS)
      .putExtra(PackageInstaller.EXTRA_SESSION_ID, 8)
      .putExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE_ABORTED)

    PersonalApkInstallReceiver().onReceive(context, status)

    assertTrue(prompted.isDone && !prompted.get())
    assertNull(shadowOf(context).nextStartedActivity)
  }

  @Test
  fun receiverTreatsAPendingStatusWithoutAConfirmationAsNotPrompted() {
    val context = RuntimeEnvironment.getApplication()
    val prompted = PersonalApkInstallSignals.expect(9)
    val status = Intent(PersonalApkInstaller.ACTION_INSTALL_STATUS)
      .putExtra(PackageInstaller.EXTRA_SESSION_ID, 9)
      .putExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_PENDING_USER_ACTION)

    PersonalApkInstallReceiver().onReceive(context, status)

    assertNotNull(prompted.get())
    assertFalse(prompted.get())
  }

  @Test
  fun abandonsOnlyTheSessionThisModuleCreated() {
    val context = RuntimeEnvironment.getApplication()
    val installer = context.packageManager.packageInstaller
    val params = { PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL) }
    val ours = installer.createSession(params())
    val unrelated = installer.createSession(params())
    PersonalApkInstaller.sessions(context).edit().putInt("session_id", ours).commit()

    PersonalApkInstaller.abandonPreviousSession(context, installer)

    assertNull(installer.getSessionInfo(ours))
    assertNotNull(installer.getSessionInfo(unrelated))
    assertFalse(PersonalApkInstaller.sessions(context).contains("session_id"))
  }

  @Test
  fun anExpiredOrRemovedLinkIsMissingAndEveryOtherFailureIsUnavailable() {
    assertEquals(InstallOutcome.MISSING, failedDownloadOutcome(DownloadResult.Missing))
    assertEquals(InstallOutcome.UNAVAILABLE, failedDownloadOutcome(DownloadResult.Failed))
    assertEquals("missing", InstallOutcome.MISSING.value)
    assertEquals("mismatch", InstallOutcome.MISMATCH.value)
  }

  @Test
  fun copiesAWholeDownloadWithinTheDeadline() {
    val directory = PersonalApkCache(RuntimeEnvironment.getApplication()).reset()
    val target = File(directory, "update.apk.part")
    val bytes = ByteArray(300_000) { (it % 251).toByte() }

    val copied = PersonalApkDownloader.copyWithinLimit(
      ByteArrayInputStream(bytes), bytes.size.toLong(), target, deadlineNanos = 1_000, now = { 0L }
    )

    assertTrue(copied)
    assertEquals(bytes.toList(), target.readBytes().toList())
  }

  @Test
  fun givesUpOnADownloadThatOutlastsItsDeadline() {
    val directory = PersonalApkCache(RuntimeEnvironment.getApplication()).reset()
    var clock = 0L
    val trickle = object : java.io.InputStream() {
      override fun read(): Int = 1

      override fun read(buffer: ByteArray, offset: Int, length: Int): Int {
        clock += 400
        buffer[offset] = 1
        return 1
      }
    }

    val copied = PersonalApkDownloader.copyWithinLimit(
      trickle, -1, File(directory, "update.apk.part"), deadlineNanos = 1_000, now = { clock }
    )

    assertFalse(copied)
  }

  @Test
  fun refusesAnEmptyOrOversizedDownload() {
    val directory = PersonalApkCache(RuntimeEnvironment.getApplication()).reset()
    val target = File(directory, "update.apk.part")
    assertFalse(
      PersonalApkDownloader.copyWithinLimit(ByteArrayInputStream(ByteArray(0)), 0, target, 1_000, { 0L })
    )
    assertFalse(
      PersonalApkDownloader.copyWithinLimit(
        ByteArrayInputStream(ByteArray(10)), 769L * 1024 * 1024, target, 1_000, { 0L }
      )
    )
  }
}
