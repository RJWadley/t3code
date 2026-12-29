package expo.modules.t3personalapk

import java.io.File
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL

sealed interface DownloadResult {
  data class Downloaded(val file: File) : DownloadResult

  /** The release or asset does not exist (yet). */
  data object Missing : DownloadResult

  data object Failed : DownloadResult
}

object PersonalApkDownloader {
  private const val CONNECT_TIMEOUT_MS = 15_000
  private const val READ_TIMEOUT_MS = 30_000
  private const val MAX_BYTES = 768L * 1024 * 1024

  /**
   * Downloads [url] into [directory]. Only https is accepted; HttpURLConnection follows https-to-https
   * redirects, which GitHub release downloads use, and never downgrades to http.
   */
  fun download(url: String, directory: File): DownloadResult {
    if (!url.startsWith("https://")) return DownloadResult.Failed
    val partial = File(directory, "update.apk.part")
    val target = File(directory, "update.apk")
    val connection = try {
      URL(url).openConnection() as HttpURLConnection
    } catch (_: IOException) {
      return DownloadResult.Failed
    }
    return try {
      connection.connectTimeout = CONNECT_TIMEOUT_MS
      connection.readTimeout = READ_TIMEOUT_MS
      connection.instanceFollowRedirects = true
      when (connection.responseCode) {
        HttpURLConnection.HTTP_OK -> {
          if (!copyWithinLimit(connection, partial) || !partial.renameTo(target)) {
            DownloadResult.Failed
          } else {
            DownloadResult.Downloaded(target)
          }
        }
        HttpURLConnection.HTTP_NOT_FOUND, HttpURLConnection.HTTP_GONE -> DownloadResult.Missing
        else -> DownloadResult.Failed
      }
    } catch (_: IOException) {
      DownloadResult.Failed
    } finally {
      connection.disconnect()
      partial.delete()
    }
  }

  private fun copyWithinLimit(connection: HttpURLConnection, to: File): Boolean {
    if (connection.contentLengthLong > MAX_BYTES) return false
    var total = 0L
    connection.inputStream.use { input ->
      to.outputStream().use { output ->
        val buffer = ByteArray(DEFAULT_BUFFER_SIZE)
        while (true) {
          val read = input.read(buffer)
          if (read < 0) break
          total += read
          if (total > MAX_BYTES) return false
          output.write(buffer, 0, read)
        }
      }
    }
    return total > 0
  }
}
