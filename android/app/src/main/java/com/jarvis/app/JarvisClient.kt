package com.jarvis.app

import kotlinx.coroutines.*
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import okhttp3.*
import org.json.JSONObject
import java.util.concurrent.TimeUnit

enum class ConnectionState { DISCONNECTED, CONNECTING, CONNECTED, ERROR }

data class ChatMessage(
    val role: String,  // "user" or "assistant"
    val text: String,
    val timestamp: Long = System.currentTimeMillis()
)

data class DeskData(
    val briefing: String = "",
    val todos: List<TodoItem> = emptyList(),
    val todoDone: Int = 0,
    val todoCount: Int = 0,
    val messages: List<InboxMsg> = emptyList(),
    val unread: Int = 0,
    val feeds: List<FeedItem> = emptyList(),
    val memos: List<MemoItem> = emptyList()
)
data class TodoItem(val id: String, val text: String, val done: Boolean = false, val due: String = "")
data class InboxMsg(val id: String, val from: String, val subject: String, val snippet: String, val at: String, val read: Boolean)
data class FeedItem(val title: String, val source: String, val url: String, val at: String)
data class NewsItem(val title: String, val summary: String, val url: String, val source: String,
                    val feed: String, val severity: String, val kind: String, val time: String)
data class MemoItem(val id: String, val label: String, val duration: String, val at: String)
data class NewsFeed(val id: String, val name: String, val items: Int, val error: String)

data class WeatherData(
    val location: String = "",
    val temp: Double = 0.0,
    val feelsLike: Double = 0.0,
    val condition: String = "",
    val humidity: Int = 0,
    val wind: Double = 0.0,
    val windDir: String = "",
    val aqi: Int = 0,
    val aqiLabel: String = "",
    val unit: String = "metric",
    val sunrise: String = "",
    val sunset: String = ""
)

data class SecurityData(
    val level: String = "clear",
    val events: List<SecurityEvent> = emptyList(),
    val connections: List<NetConn> = emptyList()
)
data class SecurityEvent(val id: Int, val severity: String, val category: String, val source: String, val detail: String, val at: String)
data class NetConn(val process: String, val remote: String, val port: Int, val state: String, val bytes: Long)

class JarvisClient(private val scope: CoroutineScope) {

    private val client = OkHttpClient.Builder()
        .readTimeout(0, TimeUnit.MILLISECONDS)
        .pingInterval(20, TimeUnit.SECONDS)
        .build()

    private var ws: WebSocket? = null
    private var token: String = ""
    private var wsUrl: String = ""

    private val _state = MutableStateFlow(ConnectionState.DISCONNECTED)
    val state: StateFlow<ConnectionState> = _state

    private val _messages = MutableStateFlow<List<ChatMessage>>(emptyList())
    val messages: StateFlow<List<ChatMessage>> = _messages

    private val _agentState = MutableStateFlow("idle")
    val agentState: StateFlow<String> = _agentState

    private val _error = MutableStateFlow("")
    val error: StateFlow<String> = _error

    private val _theme = MutableStateFlow("ion")
    val theme: StateFlow<String> = _theme

    private val _desk = MutableStateFlow(DeskData())
    val desk: StateFlow<DeskData> = _desk

    private val _weather = MutableStateFlow(WeatherData())
    val weather: StateFlow<WeatherData> = _weather

    private val _security = MutableStateFlow(SecurityData())
    val security: StateFlow<SecurityData> = _security

    private val _news = MutableStateFlow<List<NewsItem>>(emptyList())
    val news: StateFlow<List<NewsItem>> = _news
    private val _newsFeeds = MutableStateFlow(0)
    val newsFeeds: StateFlow<Int> = _newsFeeds
    private val _feedList = MutableStateFlow<List<NewsFeed>>(emptyList())
    val feedList: StateFlow<List<NewsFeed>> = _feedList

    private var currentDelta = StringBuilder()
    private var currentRunId = ""

    private var lastHost = "127.0.0.1"
    private var lastPort = 47821
    private var shouldReconnect = true
    private var reconnectJob: Job? = null
    private var reconnectAttempt = 0
    private val maxBackoff = 30_000L

    private var hosts: List<String> = listOf("127.0.0.1")

    fun connect(host: String = "127.0.0.1", port: Int = 47821) {
        lastHost = host
        lastPort = port
        hosts = buildList {
            add(host)
            if (host != "127.0.0.1") add("127.0.0.1")
        }
        shouldReconnect = true
        reconnectAttempt = 0
        reconnectJob?.cancel()
        ws?.close(1000, "new connection")

        scope.launch(Dispatchers.IO) {
            doConnect(port)
        }
    }

    private suspend fun doConnect(port: Int) {
        _state.value = ConnectionState.CONNECTING
        _error.value = ""

        val pairClient = OkHttpClient.Builder()
            .connectTimeout(3, TimeUnit.SECONDS)
            .readTimeout(5, TimeUnit.SECONDS)
            .build()

        for (h in hosts) {
            try {
                val pairReq = Request.Builder()
                    .url("http://$h:$port/api/pair")
                    .header("Host", "$h:$port")
                    .build()
                val resp = pairClient.newCall(pairReq).execute()
                if (!resp.isSuccessful) continue
                val body = JSONObject(resp.body?.string() ?: "{}")
                token = body.optString("token", "")
                wsUrl = body.optString("ws", "ws://$h:$port/ws")
                if (token.isEmpty()) continue
                lastHost = h
                connectWs(h, port)
                return
            } catch (_: Exception) {
                continue
            }
        }

        _state.value = ConnectionState.ERROR
        _error.value = "Could not reach Jarvis on any address"
        scheduleReconnect()
    }

    private fun scheduleReconnect() {
        if (!shouldReconnect) return
        reconnectJob?.cancel()
        reconnectJob = scope.launch(Dispatchers.IO) {
            val delayMs = (1000L * (1 shl reconnectAttempt.coerceAtMost(5))).coerceAtMost(maxBackoff)
            reconnectAttempt++
            delay(delayMs)
            if (shouldReconnect && _state.value != ConnectionState.CONNECTED) {
                doConnect(lastPort)
            }
        }
    }

    private fun connectWs(host: String, port: Int) {
        val url = wsUrl.ifEmpty { "ws://$host:$port/ws" }
        val request = Request.Builder()
            .url(url)
            .header("Host", "$host:$port")
            .build()

        ws = client.newWebSocket(request, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                val hello = JSONObject().apply {
                    put("type", "hello")
                    put("token", token)
                    put("v", 1)
                }
                webSocket.send(hello.toString())
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                scope.launch { handleMessage(text) }
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                _state.value = ConnectionState.ERROR
                _error.value = "WebSocket error: ${t.message}"
                scheduleReconnect()
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                _state.value = ConnectionState.DISCONNECTED
                scheduleReconnect()
            }
        })
    }

    private fun handleMessage(raw: String) {
        try {
            val msg = JSONObject(raw)
            when (msg.optString("type")) {
                "ready" -> {
                    _state.value = ConnectionState.CONNECTED
                    reconnectAttempt = 0
                    _agentState.value = msg.optString("state", "idle")
                    val settings = msg.optJSONObject("settings")
                    if (settings != null) _theme.value = settings.optString("theme", "ion")
                    // Load history
                    val history = msg.optJSONArray("history")
                    if (history != null) {
                        val msgs = mutableListOf<ChatMessage>()
                        for (i in 0 until history.length()) {
                            val h = history.getJSONObject(i)
                            msgs.add(ChatMessage(
                                role = h.optString("role", "user"),
                                text = h.optString("text", "")
                            ))
                        }
                        _messages.value = msgs
                    }
                }
                "state" -> {
                    _agentState.value = msg.optString("state", "idle")
                }
                "user.echo" -> {
                    addMessage(ChatMessage("user", msg.optString("text", "")))
                }
                "assistant.start" -> {
                    currentDelta.clear()
                    currentRunId = msg.optString("run_id", "")
                }
                "assistant.delta" -> {
                    currentDelta.append(msg.optString("text", ""))
                    // Update the last assistant message in-place for streaming
                    updateStreamingMessage(currentDelta.toString())
                }
                "assistant.done" -> {
                    if (currentDelta.isNotEmpty()) {
                        finalizeStreamingMessage(currentDelta.toString())
                    }
                    currentDelta.clear()
                }
                "error" -> {
                    addMessage(ChatMessage("assistant", "Error: ${msg.optString("message", "Unknown error")}"))
                }
                "settings" -> {
                    val settings = msg.optJSONObject("settings")
                    if (settings != null) _theme.value = settings.optString("theme", "ion")
                }
                "notice" -> {
                    // Silently handle notices
                }
                "desk" -> {
                    parseDeskData(msg)
                }
                "weather" -> {
                    parseWeatherData(msg)
                }
                "audit.page" -> {
                    parseSecurityData(msg)
                }
                "integrations", "connections" -> {
                    // Connection status updates
                }
            }
        } catch (_: Exception) {
            // Ignore parse errors for unknown message types
        }
    }

    private fun addMessage(msg: ChatMessage) {
        _messages.value = _messages.value + msg
    }

    private fun updateStreamingMessage(text: String) {
        val current = _messages.value.toMutableList()
        if (current.isNotEmpty() && current.last().role == "assistant_streaming") {
            current[current.lastIndex] = ChatMessage("assistant_streaming", text)
        } else {
            current.add(ChatMessage("assistant_streaming", text))
        }
        _messages.value = current
    }

    private fun finalizeStreamingMessage(text: String) {
        val current = _messages.value.toMutableList()
        if (current.isNotEmpty() && current.last().role == "assistant_streaming") {
            current[current.lastIndex] = ChatMessage("assistant", text)
        } else {
            current.add(ChatMessage("assistant", text))
        }
        _messages.value = current
    }

    fun send(text: String) {
        val msg = JSONObject().apply {
            put("type", "user.message")
            put("text", text)
        }
        ws?.send(msg.toString())
    }

    fun cancel() {
        val msg = JSONObject().apply { put("type", "run.cancel") }
        ws?.send(msg.toString())
    }

    fun disconnect() {
        shouldReconnect = false
        reconnectJob?.cancel()
        ws?.close(1000, "user disconnected")
        ws = null
        _state.value = ConnectionState.DISCONNECTED
    }

    fun newConversation() {
        val msg = JSONObject().apply { put("type", "conversation.new") }
        ws?.send(msg.toString())
        _messages.value = emptyList()
    }

    fun requestDesk(fresh: Boolean = false) {
        val msg = JSONObject().apply {
            put("type", "desk.get")
            put("fresh", fresh)
        }
        ws?.send(msg.toString())
    }

    fun requestWeather(location: String = "", fresh: Boolean = false) {
        val msg = JSONObject().apply {
            put("type", "weather.get")
            put("location", location)
            put("units", "metric")
            put("fresh", fresh)
        }
        ws?.send(msg.toString())
    }

    fun requestAudit(limit: Int = 50) {
        val msg = JSONObject().apply {
            put("type", "audit.query")
            put("limit", limit)
        }
        ws?.send(msg.toString())
    }

    fun deskAction(action: String, id: String = "", text: String = "") {
        val msg = JSONObject().apply {
            put("type", "desk.action")
            put("action", action)
            if (id.isNotEmpty()) put("id", id)
            if (text.isNotEmpty()) put("text", text)
        }
        ws?.send(msg.toString())
    }

    private fun parseDeskData(msg: JSONObject) {
        try {
            val briefing = msg.optString("briefing", "")
            val todosArr = msg.optJSONObject("todos")
            val todos = mutableListOf<TodoItem>()
            var todoDone = 0; var todoCount = 0
            if (todosArr != null) {
                todoDone = todosArr.optInt("done", 0)
                todoCount = todosArr.optInt("count", 0)
                val items = todosArr.optJSONArray("items")
                if (items != null) for (i in 0 until items.length()) {
                    val it = items.getJSONObject(i)
                    todos.add(TodoItem(it.optString("id"), it.optString("text"), it.optBoolean("done", false), it.optString("due", "")))
                }
            }
            val messagesArr = msg.optJSONObject("messages")
            val inbox = mutableListOf<InboxMsg>()
            var unread = 0
            if (messagesArr != null) {
                unread = messagesArr.optInt("unread", 0)
                val items = messagesArr.optJSONArray("items")
                if (items != null) for (i in 0 until items.length()) {
                    val it = items.getJSONObject(i)
                    inbox.add(InboxMsg(it.optString("id"), it.optString("from"), it.optString("subject"),
                        it.optString("snippet"), it.optString("at"), it.optBoolean("read", false)))
                }
            }
            val feedsObj = msg.optJSONObject("feeds")
            val feeds = mutableListOf<FeedItem>()
            if (feedsObj != null) {
                val items = feedsObj.optJSONArray("items")
                if (items != null) for (i in 0 until items.length()) {
                    val it = items.getJSONObject(i)
                    feeds.add(FeedItem(it.optString("title"), it.optString("source"), it.optString("url"), it.optString("at")))
                }
            }
            val newsObj = msg.optJSONObject("news")
            val newsItems = mutableListOf<NewsItem>()
            if (newsObj != null) {
                val nArr = newsObj.optJSONArray("items")
                if (nArr != null) for (i in 0 until nArr.length()) {
                    val n = nArr.getJSONObject(i)
                    newsItems.add(NewsItem(
                        n.optString("title"), n.optString("summary"), n.optString("url"),
                        n.optString("source"), n.optString("feed"), n.optString("severity", "info"),
                        n.optString("kind"), n.optString("time")))
                }
            }
            val newsFeedCount = newsObj?.optInt("feeds", 0) ?: 0
            val feedListArr = newsObj?.optJSONArray("feed_list")
            val parsedFeeds = mutableListOf<NewsFeed>()
            if (feedListArr != null) for (i in 0 until feedListArr.length()) {
                val f = feedListArr.getJSONObject(i)
                parsedFeeds.add(NewsFeed(f.optString("id"), f.optString("name"),
                    f.optInt("items", 0), f.optString("error", "")))
            }
            _news.value = newsItems
            _newsFeeds.value = newsFeedCount
            _feedList.value = parsedFeeds
            _desk.value = DeskData(briefing, todos, todoDone, todoCount, inbox, unread, feeds, emptyList())
        } catch (_: Exception) {}
    }

    private fun parseWeatherData(msg: JSONObject) {
        try {
            val loc = msg.optString("location", "")
            val now = msg.optJSONObject("now")
            if (now != null) {
                val air = msg.optJSONObject("air")
                _weather.value = WeatherData(
                    location = loc,
                    temp = now.optDouble("temperature", 0.0),
                    feelsLike = now.optDouble("feels_like", 0.0),
                    condition = now.optString("condition", ""),
                    humidity = now.optInt("humidity", 0),
                    wind = now.optDouble("wind_speed", 0.0),
                    windDir = now.optString("wind_direction", ""),
                    aqi = air?.optInt("us_aqi", 0) ?: 0,
                    aqiLabel = air?.optString("category", "") ?: "",
                    unit = msg.optString("unit", "metric"),
                    sunrise = msg.optString("sunrise", ""),
                    sunset = msg.optString("sunset", "")
                )
            }
        } catch (_: Exception) {}
    }

    private fun parseSecurityData(msg: JSONObject) {
        try {
            val evts = mutableListOf<SecurityEvent>()
            val rows = msg.optJSONArray("rows")
            if (rows != null) for (i in 0 until rows.length()) {
                val r = rows.getJSONObject(i)
                evts.add(SecurityEvent(
                    r.optInt("id"), r.optString("severity", "info"),
                    r.optString("category", ""), r.optString("source", "tool"),
                    r.optString("detail", ""), r.optString("at", "")
                ))
            }
            _security.value = SecurityData(events = evts)
        } catch (_: Exception) {}
    }
}
