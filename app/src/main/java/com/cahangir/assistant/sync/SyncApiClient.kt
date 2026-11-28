package com.cahangir.assistant.sync

import org.json.JSONArray
import org.json.JSONObject

/** Pairing and device-management calls to the Debian server. */
object SyncApiClient {

    /** Registers this device. The admin token is sent once in a header and never stored. */
    fun registerDevice(serverUrl: String, adminToken: String, deviceId: String, deviceName: String): Result<String> = try {
        val body = JSONObject().put("device_id", deviceId).put("device_name", deviceName).put("platform", "android").toString()
        val (code, text) = SyncEngine.http("POST", "${serverUrl.trimEnd('/')}/api/auth/register-device", null, body, 10000, mapOf("X-Admin-Token" to adminToken.trim()))
        when (code) {
            200 -> Result.success(JSONObject(text).getString("api_token"))
            403 -> Result.failure(Exception("Admin token yanlışdır."))
            429 -> Result.failure(Exception("Çox uğursuz cəhd — 10 dəqiqə sonra yenidən yoxlayın."))
            else -> Result.failure(Exception("HTTP $code: ${text.take(200)}"))
        }
    } catch (e: Exception) {
        Result.failure(e)
    }

    fun health(serverUrl: String): Result<JSONObject> = try {
        val (code, text) = SyncEngine.http("GET", "${serverUrl.trimEnd('/')}/api/health", null, null, 5000)
        if (code == 200) Result.success(JSONObject(text)) else Result.failure(Exception("HTTP $code"))
    } catch (e: Exception) {
        Result.failure(e)
    }

    fun listPairedDevices(serverUrl: String, deviceToken: String): Result<JSONArray> = try {
        val (code, text) = SyncEngine.http("GET", "${serverUrl.trimEnd('/')}/api/devices", deviceToken, null, 8000)
        if (code == 200) Result.success(JSONArray(text)) else Result.failure(Exception(SyncEngine.httpError(code, text)))
    } catch (e: Exception) {
        Result.failure(e)
    }

    fun revokeDevice(serverUrl: String, adminToken: String, deviceId: String): Result<Unit> = try {
        val body = JSONObject().put("device_id", deviceId).toString()
        val (code, text) = SyncEngine.http("POST", "${serverUrl.trimEnd('/')}/api/auth/revoke-device", null, body, 8000, mapOf("X-Admin-Token" to adminToken.trim()))
        when (code) {
            200 -> Result.success(Unit)
            403 -> Result.failure(Exception("Admin token yanlışdır."))
            else -> Result.failure(Exception("HTTP $code: ${text.take(200)}"))
        }
    } catch (e: Exception) {
        Result.failure(e)
    }

    /** Authenticated POST to the AI router; returns (http status, body). */
    fun aiPost(serverUrl: String, deviceToken: String, path: String, body: JSONObject): Pair<Int, String> =
        SyncEngine.http("POST", "${serverUrl.trimEnd('/')}$path", deviceToken, body.toString(), 60000)

    fun aiGet(serverUrl: String, deviceToken: String, path: String): Pair<Int, String> =
        SyncEngine.http("GET", "${serverUrl.trimEnd('/')}$path", deviceToken, null, 10000)

    /** Server endpoints the WebView may call through CahangirBridge.serverApi. */
    private val API_PREFIXES = listOf("/api/google/", "/api/proposals", "/api/ingest/")

    fun allowedApiPath(path: String): Boolean =
        !path.contains("..") && !path.contains("://") && API_PREFIXES.any { path.startsWith(it) }

    fun apiCall(serverUrl: String, deviceToken: String, method: String, path: String, body: String?): Pair<Int, String> {
        require(allowedApiPath(path)) { "path not allowed" }
        require(method in setOf("GET", "POST", "PUT", "DELETE")) { "method" }
        return SyncEngine.http(method, "${serverUrl.trimEnd('/')}$path", deviceToken, body, 120000)
    }

    /** Raw upload (audio) to the ingestion endpoint. */
    fun uploadRaw(serverUrl: String, deviceToken: String, path: String, data: ByteArray): Pair<Int, String> {
        require(allowedApiPath(path)) { "path not allowed" }
        val conn = java.net.URL("${serverUrl.trimEnd('/')}$path").openConnection() as java.net.HttpURLConnection
        try {
            conn.requestMethod = "POST"
            conn.connectTimeout = 8000
            conn.readTimeout = 30 * 60 * 1000
            conn.doOutput = true
            conn.setFixedLengthStreamingMode(data.size)
            conn.setRequestProperty("Authorization", "Bearer $deviceToken")
            conn.setRequestProperty("Content-Type", "application/octet-stream")
            conn.setRequestProperty("Accept", "application/json")
            conn.outputStream.use { it.write(data) }
            val code = conn.responseCode
            val stream = if (code in 200..299) conn.inputStream else conn.errorStream
            return code to (stream?.bufferedReader(Charsets.UTF_8)?.use { it.readText() } ?: "")
        } finally {
            conn.disconnect()
        }
    }
}
