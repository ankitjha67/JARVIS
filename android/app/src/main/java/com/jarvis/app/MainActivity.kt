package com.jarvis.app

import android.Manifest
import android.content.Context
import android.content.Intent
import android.content.SharedPreferences
import android.content.pm.PackageManager
import android.os.Bundle
import android.speech.RecognitionListener
import android.speech.RecognizerIntent
import android.speech.SpeechRecognizer
import androidx.activity.ComponentActivity
import androidx.activity.compose.BackHandler
import androidx.activity.compose.setContent
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.animation.*
import androidx.compose.animation.core.*
import androidx.compose.foundation.*
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyRow
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.Send
import androidx.compose.material.icons.filled.*
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.compositionLocalOf
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.drawBehind
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.drawscope.rotate
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.core.content.ContextCompat
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import java.text.SimpleDateFormat
import java.util.Calendar
import java.util.Date
import java.util.Locale
import kotlin.math.PI
import kotlin.math.cos
import kotlin.math.sin
import kotlin.random.Random

// ---------------------------------------------------------------------------
// Palette
// ---------------------------------------------------------------------------

data class JarvisPalette(
    val bg: Color, val surface: Color, val accent: Color, val accentDim: Color,
    val text: Color, val textDim: Color, val user: Color, val assistant: Color,
    val error: Color, val success: Color, val warn: Color
)

val IonPalette = JarvisPalette(
    bg = Color(0xFF050A14), surface = Color(0xFF0C1221),
    accent = Color(0xFF00D4FF), accentDim = Color(0xFF0094B3),
    text = Color(0xFFD6ECFF), textDim = Color(0xFF4A6070),
    user = Color(0xFF1A2332), assistant = Color(0xFF0D1520),
    error = Color(0xFFFF2244), success = Color(0xFF00FF88), warn = Color(0xFFFFAA00)
)
val HolographicPalette = JarvisPalette(
    bg = Color(0xFF030711), surface = Color(0xFF0A0F1C),
    accent = Color(0xFF00F0FF), accentDim = Color(0xFF0266FF),
    text = Color(0xFFE0E2F1), textDim = Color(0xFF4A5568),
    user = Color(0xFF0F172A), assistant = Color(0xFF0B1120),
    error = Color(0xFFFF2A6D), success = Color(0xFF00F5A0), warn = Color(0xFFFFBB33)
)
val SovereignPalette = JarvisPalette(
    bg = Color(0xFF06060A), surface = Color(0xFF0E0E14),
    accent = Color(0xFFF2CA50), accentDim = Color(0xFFD4AF37),
    text = Color(0xFFE4E1E7), textDim = Color(0xFF55504A),
    user = Color(0xFF1E1C18), assistant = Color(0xFF131317),
    error = Color(0xFFA84234), success = Color(0xFFE0CBB7), warn = Color(0xFFD4AF37)
)
fun paletteFor(theme: String) = when (theme) {
    "holographic" -> HolographicPalette; "sovereign" -> SovereignPalette; else -> IonPalette
}
val LocalPalette = compositionLocalOf { IonPalette }

// ---------------------------------------------------------------------------
// Activity
// ---------------------------------------------------------------------------

class MainActivity : ComponentActivity() {
    private val clientScope = CoroutineScope(SupervisorJob() + Dispatchers.Main)
    private val jarvis = JarvisClient(clientScope)
    private var speechRecognizer: SpeechRecognizer? = null
    private lateinit var prefs: SharedPreferences

    private val requestPermission = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted -> if (granted) startVoiceInput() }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        prefs = getSharedPreferences("jarvis_connection", Context.MODE_PRIVATE)
        val host = prefs.getString("host", "192.168.29.250") ?: "192.168.29.250"
        val port = prefs.getInt("port", 47821)
        setContent {
            JarvisApp(jarvis, ::onVoiceClick, host, port) { h, p ->
                prefs.edit().putString("host", h).putInt("port", p).apply()
            }
        }
        jarvis.connect(host, port)
    }

    override fun onResume() {
        super.onResume()
        if (jarvis.state.value != ConnectionState.CONNECTED &&
            jarvis.state.value != ConnectionState.CONNECTING) {
            val host = prefs.getString("host", "192.168.29.250") ?: "192.168.29.250"
            jarvis.connect(host, prefs.getInt("port", 47821))
        }
    }

    private fun onVoiceClick() {
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO)
            == PackageManager.PERMISSION_GRANTED) startVoiceInput()
        else requestPermission.launch(Manifest.permission.RECORD_AUDIO)
    }

    private fun startVoiceInput() {
        speechRecognizer?.destroy()
        speechRecognizer = SpeechRecognizer.createSpeechRecognizer(this).apply {
            setRecognitionListener(object : RecognitionListener {
                override fun onResults(results: Bundle?) {
                    results?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)
                        ?.firstOrNull()?.takeIf { it.isNotBlank() }?.let { jarvis.send(it) }
                }
                override fun onReadyForSpeech(params: Bundle?) {}
                override fun onBeginningOfSpeech() {}
                override fun onRmsChanged(rmsdB: Float) {}
                override fun onBufferReceived(buffer: ByteArray?) {}
                override fun onEndOfSpeech() {}
                override fun onError(error: Int) {}
                override fun onPartialResults(partialResults: Bundle?) {}
                override fun onEvent(eventType: Int, params: Bundle?) {}
            })
            startListening(Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH).apply {
                putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
                putExtra(RecognizerIntent.EXTRA_LANGUAGE, "en-US")
            })
        }
    }

    override fun onDestroy() {
        super.onDestroy()
        speechRecognizer?.destroy()
        jarvis.disconnect()
    }
}

// ---------------------------------------------------------------------------
// App shell — HUD dashboard vs Chat
// ---------------------------------------------------------------------------

enum class AppView { HUD, CHAT, BRIEF, SECURITY, TASKS, NEWS, HEALTH, SETTINGS }

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun JarvisApp(
    jarvis: JarvisClient,
    onVoiceClick: () -> Unit,
    savedHost: String, savedPort: Int,
    onSaveConnection: (String, Int) -> Unit
) {
    val connectionState by jarvis.state.collectAsState()
    val messages by jarvis.messages.collectAsState()
    val agentState by jarvis.agentState.collectAsState()
    val error by jarvis.error.collectAsState()
    val theme by jarvis.theme.collectAsState()
    val desk by jarvis.desk.collectAsState()
    val weather by jarvis.weather.collectAsState()
    val security by jarvis.security.collectAsState()
    val newsItems by jarvis.news.collectAsState()
    val newsFeeds by jarvis.newsFeeds.collectAsState()
    val feedList by jarvis.feedList.collectAsState()
    var view by remember { mutableStateOf(AppView.HUD) }
    var showSettings by remember { mutableStateOf(false) }

    BackHandler(enabled = view != AppView.HUD || showSettings) {
        if (showSettings) showSettings = false
        else view = AppView.HUD
    }

    // Switch to chat only when user sends via voice (new message from user role)
    val lastMsgCount = remember { mutableIntStateOf(messages.size) }
    LaunchedEffect(messages.size) {
        if (messages.size > lastMsgCount.intValue && view == AppView.HUD) {
            val newest = messages.lastOrNull()
            if (newest?.role == "user") view = AppView.CHAT
        }
        lastMsgCount.intValue = messages.size
    }

    CompositionLocalProvider(LocalPalette provides paletteFor(theme)) {
        val c = LocalPalette.current

        if (showSettings) {
            ConnectionSettingsSheet(savedHost, savedPort, connectionState,
                onDismiss = { showSettings = false },
                onConnect = { h, p -> onSaveConnection(h, p); jarvis.connect(h, p); showSettings = false })
        }

        Box(Modifier.fillMaxSize().background(c.bg)) {
            ParticleField()

            AnimatedContent(
                targetState = view,
                transitionSpec = { fadeIn(tween(400)) togetherWith fadeOut(tween(300)) },
                label = "viewSwitch"
            ) { currentView ->
                when (currentView) {
                    AppView.HUD -> HudDashboard(
                        connectionState = connectionState,
                        agentState = agentState,
                        error = error,
                        onNavigate = { view = it },
                        onVoiceClick = onVoiceClick,
                        onSettingsClick = { showSettings = true },
                        onNewChat = { jarvis.newConversation() },
                        onReconnect = { jarvis.connect(savedHost, savedPort) }
                    )
                    AppView.CHAT -> ChatView(
                        jarvis = jarvis, messages = messages,
                        agentState = agentState, connectionState = connectionState,
                        onVoiceClick = onVoiceClick,
                        onBackToHud = { view = AppView.HUD },
                        onSettingsClick = { showSettings = true },
                        onNewChat = { jarvis.newConversation(); view = AppView.HUD }
                    )
                    AppView.BRIEF -> BriefScreen(jarvis, desk, weather, connectionState) { view = AppView.HUD }
                    AppView.SECURITY -> SecurityScreen(jarvis, security, connectionState) { view = AppView.HUD }
                    AppView.TASKS -> TasksScreen(jarvis, desk, connectionState) { view = AppView.HUD }
                    AppView.NEWS -> NewsScreen(jarvis, newsItems, newsFeeds, feedList, connectionState) { view = AppView.HUD }
                    AppView.HEALTH -> HealthScreen(jarvis, weather, connectionState) { view = AppView.HUD }
                    AppView.SETTINGS -> { showSettings = true; view = AppView.HUD }
                }
            }
        }
    }
}

// ---------------------------------------------------------------------------
// Ambient floating particles
// ---------------------------------------------------------------------------

private data class Particle(var x: Float, var y: Float, val speed: Float,
    val radius: Float, val alpha: Float, val drift: Float)

@Composable
fun ParticleField() {
    val c = LocalPalette.current
    val particles = remember {
        List(35) {
            Particle(Random.nextFloat(), Random.nextFloat(),
                0.0002f + Random.nextFloat() * 0.0005f,
                0.8f + Random.nextFloat() * 2f,
                0.08f + Random.nextFloat() * 0.18f,
                (Random.nextFloat() - 0.5f) * 0.0002f)
        }
    }
    rememberInfiniteTransition(label = "p").animateFloat(
        0f, 1f, infiniteRepeatable(tween(60000, easing = LinearEasing)), label = "t")

    Canvas(Modifier.fillMaxSize()) {
        particles.forEach { p ->
            p.y -= p.speed; p.x += p.drift
            if (p.y < -0.02f) { p.y = 1.02f; p.x = Random.nextFloat() }
            drawCircle(c.accent.copy(alpha = p.alpha), p.radius * density,
                Offset(p.x * size.width, p.y * size.height))
        }
    }
}

// ---------------------------------------------------------------------------
// HUD DASHBOARD — Augma OSO-style full launcher
// ---------------------------------------------------------------------------

@Composable
fun HudDashboard(
    connectionState: ConnectionState, agentState: String, error: String,
    onNavigate: (AppView) -> Unit, onVoiceClick: () -> Unit,
    onSettingsClick: () -> Unit, onNewChat: () -> Unit, onReconnect: () -> Unit
) {
    val c = LocalPalette.current
    val isConnected = connectionState == ConnectionState.CONNECTED
    val isBusy = agentState == "thinking" || agentState == "acting"
    val time = remember { SimpleDateFormat("HH:mm", Locale.getDefault()).format(Date()) }

    Column(
        modifier = Modifier.fillMaxSize().statusBarsPadding().navigationBarsPadding()
    ) {
        // ---- TOP NAV TABS ----
        TopNavTabs(isConnected)

        // ---- MAIN CONTENT (scrollable) ----
        Column(
            modifier = Modifier.weight(1f).verticalScroll(rememberScrollState())
                .padding(horizontal = 12.dp),
            horizontalAlignment = Alignment.CenterHorizontally
        ) {
            // ---- SECONDARY STATUS ROW ----
            Row(Modifier.fillMaxWidth().padding(vertical = 2.dp),
                horizontalArrangement = Arrangement.SpaceBetween) {
                Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                    HudLabel("SHIFT", c.textDim); HudLabel("AUTO", c.accent)
                }
                Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                    HudLabel("CENTRAL", c.textDim); HudLabel("ACTIVE", c.success)
                }
                Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                    HudLabel("COMMS", c.textDim); HudLabel("OPEN", c.accent)
                }
            }

            // ---- ARC REACTOR HUD with metric circles ----
            Box(
                modifier = Modifier.fillMaxWidth().height(260.dp),
                contentAlignment = Alignment.Center
            ) {
                ArcReactorHud(
                    isConnected = isConnected, isBusy = isBusy,
                    agentState = agentState, onTap = onVoiceClick,
                    modifier = Modifier.size(200.dp)
                )

                // Metric circles — 4 around the reactor
                MetricCircle("48", "PING", c.accent,
                    Modifier.align(Alignment.CenterEnd).offset(x = (-2).dp, y = (-30).dp))
                MetricCircle(if (isConnected) "0%" else "--", "ERR",
                    if (isConnected) c.success else c.error,
                    Modifier.align(Alignment.CenterEnd).offset(x = (-2).dp, y = 30.dp))
                MetricCircle("100%", "CORE", c.accent,
                    Modifier.align(Alignment.CenterStart).offset(x = 2.dp, y = (-30).dp))
                MetricCircle(if (isConnected) "OK" else "--", "NET",
                    if (isConnected) c.success else c.error,
                    Modifier.align(Alignment.CenterStart).offset(x = 2.dp, y = 30.dp))

                // Data labels flanking the reactor — top
                Column(Modifier.align(Alignment.TopStart).offset(x = 2.dp, y = 4.dp)) {
                    HudLabel("REF. J", c.textDim)
                    HudLabel("v2.1.0", c.accent)
                    Spacer(Modifier.height(2.dp))
                    HudLabel("MODEL", c.textDim)
                    HudLabel("CLAUDE", c.error)
                }
                Column(Modifier.align(Alignment.TopEnd).offset(x = (-2).dp, y = 4.dp),
                    horizontalAlignment = Alignment.End) {
                    HudLabel("PORT 47821", c.textDim)
                    HudLabel("WSv1 PROTO", c.accent)
                    Spacer(Modifier.height(2.dp))
                    HudLabel("UPLINK", c.textDim)
                    HudLabel(if (isConnected) "ACTIVE" else "DOWN", if (isConnected) c.success else c.error)
                }

                // Bottom flanking labels
                Column(Modifier.align(Alignment.BottomStart).offset(x = 2.dp, y = (-4).dp)) {
                    HudLabel("TASKS", c.textDim)
                    HudLabel("0 PENDING", c.accent)
                }
                Column(Modifier.align(Alignment.BottomEnd).offset(x = (-2).dp, y = (-4).dp),
                    horizontalAlignment = Alignment.End) {
                    HudLabel("MEMORY", c.textDim)
                    HudLabel("NOMINAL", c.accent)
                }
            }

            // ---- SYSTEM STATS BAR ----
            Surface(color = c.surface.copy(alpha = 0.3f), shape = RoundedCornerShape(4.dp),
                border = BorderStroke(0.5f.dp, c.accent.copy(alpha = 0.06f))) {
                Row(Modifier.fillMaxWidth().padding(horizontal = 8.dp, vertical = 3.dp),
                    horizontalArrangement = Arrangement.SpaceEvenly) {
                    SysLabel("MODEL", "CLAUDE")
                    SysDivider()
                    SysLabel("STATUS", if (isBusy) "BUSY" else "IDLE")
                    SysDivider()
                    SysLabel("PROTO", "WSv1")
                    SysDivider()
                    SysLabel("LATENCY", "48ms")
                    SysDivider()
                    SysLabel("QUEUE", "0")
                }
            }

            Spacer(Modifier.height(4.dp))

            // ---- GREETING ----
            Text(
                greeting().uppercase(),
                color = c.error,
                fontSize = 14.sp, fontWeight = FontWeight.Black,
                letterSpacing = 6.sp, fontFamily = FontFamily.Monospace
            )
            Spacer(Modifier.height(2.dp))

            // Briefing line
            Surface(
                color = c.error.copy(alpha = 0.08f),
                shape = RoundedCornerShape(3.dp),
                border = BorderStroke(1.dp, c.error.copy(alpha = 0.15f))
            ) {
                Text(
                    if (isConnected) "JARVIS · I NEED YOU · I'VE FINISHED THE GOOGLE LINK RES..."
                    else "CONNECTION LOST · ATTEMPTING RECONNECT · TAP TO RETRY",
                    color = if (isConnected) c.accent else c.error,
                    fontSize = 7.sp, letterSpacing = 1.sp,
                    fontWeight = FontWeight.Bold, fontFamily = FontFamily.Monospace,
                    modifier = Modifier.padding(horizontal = 8.dp, vertical = 3.dp),
                    maxLines = 1, overflow = TextOverflow.Ellipsis
                )
            }

            // ---- WAVEFORM ----
            Spacer(Modifier.height(4.dp))
            WaveformDisplay(isBusy, agentState)

            // ---- NOTIFICATION FEED ----
            Spacer(Modifier.height(4.dp))
            NotificationFeed(isConnected, agentState, error)

            // ---- INFO TILES 2 ROWS ----
            Spacer(Modifier.height(6.dp))
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                DashTile("CHAT", Icons.Default.ChatBubble, onClick = { onNavigate(AppView.CHAT) },
                    modifier = Modifier.weight(1f))
                DashTile("BRIEF", Icons.Default.Article, onClick = { onNavigate(AppView.BRIEF) },
                    badge = if (isConnected) "LIVE" else null,
                    modifier = Modifier.weight(1f))
                DashTile("TASKS", Icons.Default.TaskAlt, onClick = { onNavigate(AppView.TASKS) },
                    modifier = Modifier.weight(1f))
                DashTile("SECURITY", Icons.Default.Shield, onClick = { onNavigate(AppView.SECURITY) },
                    modifier = Modifier.weight(1f))
            }
            Spacer(Modifier.height(4.dp))
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                DashTile("NEWS", Icons.Default.Newspaper, onClick = { onNavigate(AppView.NEWS) },
                    modifier = Modifier.weight(1f))
                DashTile("HEALTH", Icons.Default.MonitorHeart, onClick = { onNavigate(AppView.HEALTH) },
                    modifier = Modifier.weight(1f))
                DashTile("SIMS", Icons.Default.Hub, onClick = { onNavigate(AppView.CHAT) },
                    badge = "NEW", modifier = Modifier.weight(1f))
                DashTile("FILES", Icons.Default.Folder, onClick = onSettingsClick,
                    modifier = Modifier.weight(1f))
            }

            // ---- SECONDARY SYSTEM ROW ----
            Spacer(Modifier.height(4.dp))
            Surface(color = c.surface.copy(alpha = 0.2f), shape = RoundedCornerShape(4.dp)) {
                Row(Modifier.fillMaxWidth().padding(horizontal = 8.dp, vertical = 3.dp),
                    horizontalArrangement = Arrangement.SpaceBetween) {
                    HudLabel("MOVE · NEXT-DAY HOUR · NEED 0-3 DAYS", c.textDim)
                    HudLabel("v2.1.0", c.accent)
                }
            }

            Spacer(Modifier.height(4.dp))
        }

        // ---- BOTTOM NAV BAR ----
        BottomNavBar(onVoiceClick, { onNavigate(AppView.CHAT) }, onSettingsClick, onNewChat, onReconnect,
            isConnected, connectionState)
    }
}

@Composable
fun SysDivider() {
    val c = LocalPalette.current
    Box(Modifier.width(1.dp).height(16.dp).background(c.accent.copy(alpha = 0.08f)))
}

@Composable
fun SysLabel(label: String, value: String) {
    val c = LocalPalette.current
    Column(horizontalAlignment = Alignment.CenterHorizontally) {
        Text(label, color = c.textDim, fontSize = 6.sp,
            letterSpacing = 1.sp, fontFamily = FontFamily.Monospace)
        Text(value, color = c.accent.copy(alpha = 0.7f), fontSize = 8.sp,
            fontWeight = FontWeight.Bold, letterSpacing = 1.sp,
            fontFamily = FontFamily.Monospace)
    }
}

// ---------------------------------------------------------------------------
// Top navigation tabs — COMMAND / COMMS / STATUS
// ---------------------------------------------------------------------------

@Composable
fun TopNavTabs(isConnected: Boolean) {
    val c = LocalPalette.current
    var selected by remember { mutableIntStateOf(0) }
    val tabs = listOf("COMMAND", "COMMS", "STATUS")

    Surface(color = c.surface.copy(alpha = 0.4f),
        border = BorderStroke(0.5f.dp, c.accent.copy(alpha = 0.06f))) {
        Row(
            Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 2.dp),
            verticalAlignment = Alignment.CenterVertically
        ) {
            // Pulsing dot
            PulsingDot(
                if (isConnected) ConnectionState.CONNECTED else ConnectionState.DISCONNECTED,
                ""
            )
            Spacer(Modifier.width(8.dp))
            Text("J", color = c.accent, fontSize = 14.sp, fontWeight = FontWeight.Bold,
                fontFamily = FontFamily.Monospace)
            Spacer(Modifier.width(16.dp))

            tabs.forEachIndexed { i, tab ->
                val isSel = i == selected
                Text(
                    tab,
                    color = if (isSel) c.error else c.textDim,
                    fontSize = 9.sp, fontWeight = if (isSel) FontWeight.Black else FontWeight.Medium,
                    letterSpacing = 2.sp, fontFamily = FontFamily.Monospace,
                    modifier = Modifier.clickable { selected = i }
                        .padding(horizontal = 10.dp, vertical = 10.dp)
                )
            }

            Spacer(Modifier.weight(1f))

            // Time
            val time = remember {
                SimpleDateFormat("HH:mm", Locale.getDefault()).format(Date())
            }
            Text(time, color = c.textDim, fontSize = 9.sp,
                fontFamily = FontFamily.Monospace, letterSpacing = 1.sp)
        }
    }
}

// ---------------------------------------------------------------------------
// Arc Reactor HUD — concentric rings with glowing core
// ---------------------------------------------------------------------------

@Composable
fun ArcReactorHud(
    isConnected: Boolean, isBusy: Boolean, agentState: String,
    onTap: () -> Unit, modifier: Modifier = Modifier
) {
    val c = LocalPalette.current
    val sweep by rememberInfiniteTransition(label = "arc").animateFloat(
        0f, 360f,
        infiniteRepeatable(tween(if (isBusy) 1500 else 6000, easing = LinearEasing)),
        label = "sweep"
    )
    val pulse by rememberInfiniteTransition(label = "pulse").animateFloat(
        0.5f, 1f,
        infiniteRepeatable(tween(if (isBusy) 400 else 2000, easing = EaseInOutCubic), RepeatMode.Reverse),
        label = "pulse"
    )
    val counterSweep by rememberInfiniteTransition(label = "cs").animateFloat(
        360f, 0f,
        infiniteRepeatable(tween(if (isBusy) 2000 else 8000, easing = LinearEasing)),
        label = "cs"
    )

    Box(modifier = modifier.pointerInput(Unit) { detectTapGestures { onTap() } },
        contentAlignment = Alignment.Center
    ) {
        Canvas(Modifier.fillMaxSize()) {
            val cx = size.width / 2; val cy = size.height / 2
            val maxR = size.minDimension / 2

            // ---- OUTER GLOW ----
            drawCircle(
                Brush.radialGradient(
                    listOf(c.error.copy(alpha = 0.06f * pulse), Color.Transparent),
                    center = Offset(cx, cy), radius = maxR * 1.4f
                ), radius = maxR * 1.4f, center = Offset(cx, cy)
            )

            // ---- RING 1 — outermost, dashed tick marks ----
            val r1 = maxR * 0.98f
            drawCircle(c.accent.copy(alpha = 0.08f), r1, Offset(cx, cy), style = Stroke(0.5f.dp.toPx()))
            for (i in 0..71) {
                val a = (i * 5f) * PI.toFloat() / 180f
                val inner = r1 * (if (i % 6 == 0) 0.93f else 0.96f)
                drawLine(
                    c.accent.copy(alpha = if (i % 6 == 0) 0.35f else 0.1f),
                    Offset(cx + cos(a) * inner, cy + sin(a) * inner),
                    Offset(cx + cos(a) * r1, cy + sin(a) * r1),
                    strokeWidth = if (i % 6 == 0) 1.5f.dp.toPx() else 0.5f.dp.toPx()
                )
            }

            // ---- RING 2 — main structural ring ----
            val r2 = maxR * 0.85f
            drawCircle(c.accent.copy(alpha = 0.2f * pulse), r2, Offset(cx, cy),
                style = Stroke(2.dp.toPx()))

            // ---- RING 3 — mid ring ----
            val r3 = maxR * 0.70f
            drawCircle(c.accent.copy(alpha = 0.12f), r3, Offset(cx, cy),
                style = Stroke(1.dp.toPx()))

            // ---- RED accent arcs on ring 3 ----
            val redColor = c.error.copy(alpha = 0.7f)
            drawArc(redColor, 15f, 50f, false,
                Offset(cx - r3, cy - r3), Size(r3 * 2, r3 * 2),
                style = Stroke(2.5f.dp.toPx(), cap = StrokeCap.Round))
            drawArc(redColor, 195f, 50f, false,
                Offset(cx - r3, cy - r3), Size(r3 * 2, r3 * 2),
                style = Stroke(2.5f.dp.toPx(), cap = StrokeCap.Round))
            drawArc(c.error.copy(alpha = 0.4f), 110f, 25f, false,
                Offset(cx - r3, cy - r3), Size(r3 * 2, r3 * 2),
                style = Stroke(1.5f.dp.toPx(), cap = StrokeCap.Round))
            drawArc(c.error.copy(alpha = 0.4f), 290f, 25f, false,
                Offset(cx - r3, cy - r3), Size(r3 * 2, r3 * 2),
                style = Stroke(1.5f.dp.toPx(), cap = StrokeCap.Round))

            // ---- Accent arcs on ring 2 ----
            drawArc(c.accent.copy(alpha = 0.3f), 80f, 35f, false,
                Offset(cx - r2, cy - r2), Size(r2 * 2, r2 * 2),
                style = Stroke(1.5f.dp.toPx(), cap = StrokeCap.Round))
            drawArc(c.accent.copy(alpha = 0.3f), 260f, 35f, false,
                Offset(cx - r2, cy - r2), Size(r2 * 2, r2 * 2),
                style = Stroke(1.5f.dp.toPx(), cap = StrokeCap.Round))

            // ---- RING 4 — inner core ring ----
            val r4 = maxR * 0.48f
            drawCircle(c.error.copy(alpha = 0.25f * pulse), r4, Offset(cx, cy),
                style = Stroke(2.dp.toPx()))

            // ---- RING 5 — core ring ----
            val r5 = maxR * 0.32f
            drawCircle(c.error.copy(alpha = 0.35f * pulse), r5, Offset(cx, cy),
                style = Stroke(1.5f.dp.toPx()))

            // ---- GLOWING CORE (red/pink like the reel) ----
            drawCircle(
                Brush.radialGradient(
                    listOf(
                        c.error.copy(alpha = 0.5f * pulse),
                        c.error.copy(alpha = 0.2f * pulse),
                        c.accent.copy(alpha = 0.05f),
                        Color.Transparent
                    ),
                    center = Offset(cx, cy), radius = r4
                ), r4, Offset(cx, cy)
            )

            // ---- SWEEP LINE (primary) ----
            val sweepRad = sweep * PI.toFloat() / 180f
            drawLine(
                c.accent.copy(alpha = 0.4f * pulse),
                Offset(cx, cy),
                Offset(cx + cos(sweepRad) * r1, cy + sin(sweepRad) * r1),
                strokeWidth = 1.dp.toPx(), cap = StrokeCap.Round
            )

            // ---- COUNTER-SWEEP LINE ----
            val csRad = counterSweep * PI.toFloat() / 180f
            drawLine(
                c.error.copy(alpha = 0.25f * pulse),
                Offset(cx + cos(csRad) * r4, cy + sin(csRad) * r4),
                Offset(cx + cos(csRad) * r2, cy + sin(csRad) * r2),
                strokeWidth = 0.8f.dp.toPx(), cap = StrokeCap.Round
            )

            // ---- SWEEP ARC TRAIL ----
            drawArc(
                Brush.sweepGradient(
                    0f to Color.Transparent,
                    0.12f to c.accent.copy(alpha = 0.12f),
                    0.25f to Color.Transparent
                ),
                startAngle = sweep - 50f, sweepAngle = 50f, useCenter = false,
                topLeft = Offset(cx - r2, cy - r2), size = Size(r2 * 2, r2 * 2),
                style = Stroke(3.dp.toPx())
            )

            // ---- CROSSHAIR LINES ----
            val crossA = 0.04f
            drawLine(c.accent.copy(alpha = crossA), Offset(cx - r1, cy), Offset(cx - r4, cy), 0.5f.dp.toPx())
            drawLine(c.accent.copy(alpha = crossA), Offset(cx + r4, cy), Offset(cx + r1, cy), 0.5f.dp.toPx())
            drawLine(c.accent.copy(alpha = crossA), Offset(cx, cy - r1), Offset(cx, cy - r4), 0.5f.dp.toPx())
            drawLine(c.accent.copy(alpha = crossA), Offset(cx, cy + r4), Offset(cx, cy + r1), 0.5f.dp.toPx())

            // ---- DOTS on sweep positions ----
            for (r in listOf(r2, r3)) {
                drawCircle(c.accent.copy(alpha = 0.6f * pulse), 2.5f.dp.toPx(),
                    Offset(cx + cos(sweepRad) * r, cy + sin(sweepRad) * r))
            }
            drawCircle(c.error.copy(alpha = 0.5f * pulse), 2.dp.toPx(),
                Offset(cx + cos(csRad) * r3, cy + sin(csRad) * r3))
        }

        // ---- CENTER TEXT ----
        Column(horizontalAlignment = Alignment.CenterHorizontally) {
            Text("J", color = c.error.copy(alpha = 0.9f * pulse),
                fontSize = 32.sp, fontWeight = FontWeight.Thin, fontFamily = FontFamily.Monospace)
            Spacer(Modifier.height(1.dp))
            Text(
                when {
                    isBusy && agentState == "thinking" -> "PROCESSING"
                    isBusy && agentState == "acting" -> "EXECUTING"
                    isConnected -> "STANDING BY"
                    else -> "OFFLINE"
                },
                color = if (isBusy) c.error else c.textDim,
                fontSize = 7.sp, letterSpacing = 3.sp,
                fontWeight = FontWeight.Bold, fontFamily = FontFamily.Monospace
            )
        }
    }
}

// ---------------------------------------------------------------------------
// Metric circle — small ring with value inside
// ---------------------------------------------------------------------------

@Composable
fun MetricCircle(value: String, label: String, color: Color, modifier: Modifier) {
    val c = LocalPalette.current
    Column(modifier = modifier, horizontalAlignment = Alignment.CenterHorizontally) {
        Box(
            Modifier.size(44.dp)
                .drawBehind {
                    drawCircle(color.copy(alpha = 0.08f), size.minDimension / 2)
                    drawCircle(color.copy(alpha = 0.3f), size.minDimension / 2,
                        style = Stroke(1.5f.dp.toPx()))
                },
            contentAlignment = Alignment.Center
        ) {
            Text(value, color = color, fontSize = 10.sp,
                fontWeight = FontWeight.Bold, fontFamily = FontFamily.Monospace)
        }
        Spacer(Modifier.height(2.dp))
        Text(label, color = c.textDim, fontSize = 6.sp,
            letterSpacing = 2.sp, fontFamily = FontFamily.Monospace)
    }
}

// ---------------------------------------------------------------------------
// HUD label — small monospace text
// ---------------------------------------------------------------------------

@Composable
fun HudLabel(text: String, color: Color) {
    Text(text, color = color, fontSize = 7.sp,
        letterSpacing = 2.sp, fontFamily = FontFamily.Monospace,
        fontWeight = FontWeight.Bold)
}

// ---------------------------------------------------------------------------
// Waveform display — animated audio waveform like the reel
// ---------------------------------------------------------------------------

@Composable
fun WaveformDisplay(isBusy: Boolean, agentState: String) {
    val c = LocalPalette.current
    val phase by rememberInfiniteTransition(label = "wf").animateFloat(
        0f, 2f * PI.toFloat(),
        infiniteRepeatable(tween(2000, easing = LinearEasing)),
        label = "wfp"
    )

    Column {
        Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
            Text(
                if (isBusy) (if (agentState == "thinking") "PROCESSING" else "EXECUTING")
                else "WAVEFORM",
                color = if (isBusy) c.error else c.textDim,
                fontSize = 7.sp, letterSpacing = 2.sp,
                fontWeight = FontWeight.Bold, fontFamily = FontFamily.Monospace
            )
            Spacer(Modifier.weight(1f))
            Text("AUDIO IN", color = c.textDim, fontSize = 7.sp,
                letterSpacing = 1.sp, fontFamily = FontFamily.Monospace)
        }
        Spacer(Modifier.height(3.dp))
        Canvas(
            Modifier.fillMaxWidth().height(32.dp)
                .clip(RoundedCornerShape(4.dp))
                .background(c.surface.copy(alpha = 0.3f))
        ) {
            val w = size.width; val h = size.height
            val mid = h / 2
            val points = 80
            val waveColor = if (isBusy) c.error else c.accent

            // Draw waveform
            val path = Path()
            for (i in 0..points) {
                val x = (i.toFloat() / points) * w
                val amp = if (isBusy) {
                    (sin(phase + i * 0.15f) * 0.4f + sin(phase * 1.7f + i * 0.08f) * 0.3f) * mid * 0.7f
                } else {
                    sin(phase * 0.3f + i * 0.12f) * mid * 0.15f
                }
                val y = mid + amp
                if (i == 0) path.moveTo(x, y) else path.lineTo(x, y)
            }
            drawPath(path, waveColor.copy(alpha = 0.6f), style = Stroke(1.5f.dp.toPx(), cap = StrokeCap.Round))

            // Center line
            drawLine(c.textDim.copy(alpha = 0.1f), Offset(0f, mid), Offset(w, mid), 0.5f.dp.toPx())
        }
    }
}

// ---------------------------------------------------------------------------
// Notification feed — time-stamped entries
// ---------------------------------------------------------------------------

@Composable
fun NotificationFeed(isConnected: Boolean, agentState: String, error: String) {
    val c = LocalPalette.current
    val time = remember { SimpleDateFormat("HH:mm", Locale.getDefault()).format(Date()) }

    Column {
        Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
            Box(Modifier.size(5.dp).clip(CircleShape).background(c.error))
            Spacer(Modifier.width(6.dp))
            Text("FEED", color = c.error, fontSize = 8.sp,
                fontWeight = FontWeight.Black, letterSpacing = 3.sp,
                fontFamily = FontFamily.Monospace)
            Spacer(Modifier.weight(1f))
            Text("TODAY", color = c.textDim, fontSize = 7.sp,
                letterSpacing = 1.sp, fontFamily = FontFamily.Monospace)
        }
        Spacer(Modifier.height(4.dp))

        val entries = listOf(
            Triple(time, "SYS", if (isConnected) "Connection established · WSv1" else "Connection lost"),
            Triple(time, "AI", if (agentState == "thinking") "Processing query..." else "Idle · Awaiting command"),
            Triple(time, "NET", "Port 47821 · LAN / Tailscale active"),
            Triple(time, "SEC", "Threat level: LOW · No anomalies detected"),
            Triple(time, "MEM", "Context window: 94% available · 3 sessions"),
            Triple(time, "UPD", "Last sync: ${time} · All modules current")
        ) + if (error.isNotEmpty()) listOf(Triple(time, "ERR", error)) else emptyList()

        entries.forEach { (t, tag, msg) ->
            FeedEntry(t, tag, msg, tag == "ERR")
        }
    }
}

@Composable
fun FeedEntry(time: String, tag: String, message: String, isError: Boolean = false) {
    val c = LocalPalette.current
    Row(
        Modifier.fillMaxWidth().padding(vertical = 2.dp),
        verticalAlignment = Alignment.CenterVertically
    ) {
        Text(time, color = c.textDim.copy(alpha = 0.5f), fontSize = 8.sp,
            fontFamily = FontFamily.Monospace)
        Spacer(Modifier.width(8.dp))
        Surface(
            color = if (isError) c.error.copy(alpha = 0.15f) else c.accent.copy(alpha = 0.08f),
            shape = RoundedCornerShape(3.dp)
        ) {
            Text(tag, color = if (isError) c.error else c.accent,
                fontSize = 7.sp, fontWeight = FontWeight.Bold,
                letterSpacing = 1.sp, fontFamily = FontFamily.Monospace,
                modifier = Modifier.padding(horizontal = 5.dp, vertical = 1.dp))
        }
        Spacer(Modifier.width(8.dp))
        Text(message, color = c.text.copy(alpha = 0.6f), fontSize = 10.sp,
            fontFamily = FontFamily.Monospace, maxLines = 1, overflow = TextOverflow.Ellipsis,
            modifier = Modifier.weight(1f))
    }
}

// ---------------------------------------------------------------------------
// Dashboard tile cards
// ---------------------------------------------------------------------------

@Composable
fun DashTile(
    label: String, icon: ImageVector, onClick: () -> Unit,
    badge: String? = null, modifier: Modifier = Modifier
) {
    val c = LocalPalette.current
    Surface(
        onClick = onClick,
        shape = RoundedCornerShape(10.dp),
        color = c.surface.copy(alpha = 0.4f),
        border = BorderStroke(1.dp, c.accent.copy(alpha = 0.08f)),
        modifier = modifier.height(52.dp)
    ) {
        Box(Modifier.fillMaxSize().padding(10.dp)) {
            Column(modifier = Modifier.align(Alignment.TopStart)) {
                Icon(icon, label, tint = c.accent.copy(alpha = 0.6f),
                    modifier = Modifier.size(16.dp))
                Spacer(Modifier.height(6.dp))
                Text(label, color = c.text.copy(alpha = 0.7f),
                    fontSize = 8.sp, fontWeight = FontWeight.Bold,
                    letterSpacing = 2.sp, fontFamily = FontFamily.Monospace)
            }
            if (badge != null) {
                Text(badge, color = c.error,
                    fontSize = 6.sp, fontWeight = FontWeight.Black,
                    letterSpacing = 1.sp, fontFamily = FontFamily.Monospace,
                    modifier = Modifier.align(Alignment.TopEnd))
            }
        }
    }
}

// ---------------------------------------------------------------------------
// Bottom navigation bar — VOICE / CHAT / SEARCH / CAMERA / APPS
// ---------------------------------------------------------------------------

@Composable
fun BottomNavBar(
    onVoiceClick: () -> Unit, onChatClick: () -> Unit,
    onSettingsClick: () -> Unit, onNewChat: () -> Unit,
    onReconnect: () -> Unit, isConnected: Boolean,
    connectionState: ConnectionState
) {
    val c = LocalPalette.current
    Surface(
        color = c.surface.copy(alpha = 0.5f),
        border = BorderStroke(0.5f.dp, c.accent.copy(alpha = 0.06f))
    ) {
        Row(
            Modifier.fillMaxWidth().padding(horizontal = 8.dp, vertical = 4.dp),
            horizontalArrangement = Arrangement.SpaceEvenly,
            verticalAlignment = Alignment.CenterVertically
        ) {
            NavItem("VOICE", Icons.Default.Mic, c.error) { onVoiceClick() }
            NavItem("CHAT", Icons.Default.ChatBubble, c.accent) { onChatClick() }
            NavItem("SEARCH", Icons.Default.Search, c.accent) { onChatClick() }
            NavItem("NEW", Icons.Default.Add, c.accent) { onNewChat() }
            NavItem("APPS", Icons.Default.Apps, c.accent) { onSettingsClick() }
        }
    }
}

@Composable
fun NavItem(label: String, icon: ImageVector, tint: Color, onClick: () -> Unit) {
    val c = LocalPalette.current
    Column(
        horizontalAlignment = Alignment.CenterHorizontally,
        modifier = Modifier.clickable(onClick = onClick).padding(horizontal = 8.dp, vertical = 4.dp)
    ) {
        Icon(icon, label, modifier = Modifier.size(20.dp), tint = tint.copy(alpha = 0.6f))
        Spacer(Modifier.height(2.dp))
        Text(label, color = c.textDim, fontSize = 7.sp,
            letterSpacing = 1.sp, fontFamily = FontFamily.Monospace,
            fontWeight = FontWeight.Bold)
    }
}

// ---------------------------------------------------------------------------
// Pulsing status dot
// ---------------------------------------------------------------------------

@Composable
fun PulsingDot(state: ConnectionState, agentState: String) {
    val c = LocalPalette.current
    val color = when {
        state == ConnectionState.CONNECTED && agentState == "thinking" -> c.accent
        state == ConnectionState.CONNECTED && agentState == "acting" -> c.warn
        state == ConnectionState.CONNECTED -> c.success
        state == ConnectionState.CONNECTING -> c.warn
        else -> c.error
    }
    val shouldPulse = agentState == "thinking" || agentState == "acting" || state == ConnectionState.CONNECTING
    val pulse by rememberInfiniteTransition(label = "dot").animateFloat(
        1f, if (shouldPulse) 0.3f else 1f,
        infiniteRepeatable(tween(800, easing = EaseInOutCubic), RepeatMode.Reverse), label = "da"
    )
    Box(Modifier.size(8.dp).clip(CircleShape).background(color.copy(alpha = pulse)))
}

fun greeting(): String {
    val hour = Calendar.getInstance().get(Calendar.HOUR_OF_DAY)
    return when {
        hour < 5 -> "Good Night"
        hour < 12 -> "Good Morning"
        hour < 17 -> "Good Afternoon"
        hour < 21 -> "Good Evening"
        else -> "Good Night"
    }
}

// ---------------------------------------------------------------------------
// CHAT VIEW
// ---------------------------------------------------------------------------

@Composable
fun ChatView(
    jarvis: JarvisClient, messages: List<ChatMessage>,
    agentState: String, connectionState: ConnectionState,
    onVoiceClick: () -> Unit, onBackToHud: () -> Unit,
    onSettingsClick: () -> Unit, onNewChat: () -> Unit
) {
    val c = LocalPalette.current
    var inputText by remember { mutableStateOf("") }
    val listState = rememberLazyListState()
    val focusManager = LocalFocusManager.current
    val isBusy = agentState == "thinking" || agentState == "acting"

    LaunchedEffect(messages.size) {
        if (messages.isNotEmpty()) listState.animateScrollToItem(messages.size - 1)
    }

    Column(Modifier.fillMaxSize()) {
        // Top bar
        Surface(color = c.surface.copy(alpha = 0.5f)) {
            Row(
                Modifier.fillMaxWidth().statusBarsPadding()
                    .padding(horizontal = 12.dp, vertical = 6.dp),
                verticalAlignment = Alignment.CenterVertically
            ) {
                IconButton(onClick = onBackToHud, Modifier.size(32.dp)) {
                    Icon(Icons.Default.ArrowBack, "Back", Modifier.size(18.dp), tint = c.accent)
                }
                PulsingDot(connectionState, agentState)
                Spacer(Modifier.width(8.dp))
                Text("JARVIS", color = c.accent.copy(alpha = 0.6f), fontSize = 13.sp,
                    fontWeight = FontWeight.Bold, letterSpacing = 4.sp,
                    fontFamily = FontFamily.Monospace)
                Spacer(Modifier.weight(1f))
                if (isBusy) {
                    Text(
                        if (agentState == "thinking") "PROCESSING" else "EXECUTING",
                        color = c.error, fontSize = 8.sp,
                        fontWeight = FontWeight.Bold, letterSpacing = 2.sp,
                        fontFamily = FontFamily.Monospace
                    )
                    Spacer(Modifier.width(8.dp))
                }
                IconButton(onClick = onNewChat, Modifier.size(32.dp)) {
                    Icon(Icons.Default.Add, "New", Modifier.size(16.dp), tint = c.textDim)
                }
                IconButton(onClick = onSettingsClick, Modifier.size(32.dp)) {
                    Icon(Icons.Default.Settings, "Settings", Modifier.size(16.dp), tint = c.textDim)
                }
            }
        }

        // Messages
        LazyColumn(
            state = listState,
            modifier = Modifier.weight(1f).fillMaxWidth(),
            contentPadding = PaddingValues(horizontal = 16.dp, vertical = 8.dp),
            verticalArrangement = Arrangement.spacedBy(8.dp)
        ) {
            if (messages.isEmpty()) {
                item {
                    Column(
                        Modifier.fillMaxWidth().padding(vertical = 80.dp),
                        horizontalAlignment = Alignment.CenterHorizontally
                    ) {
                        Text("J", color = c.error.copy(alpha = 0.3f), fontSize = 48.sp,
                            fontWeight = FontWeight.Thin, fontFamily = FontFamily.Monospace)
                        Spacer(Modifier.height(12.dp))
                        Text("AWAITING COMMAND", color = c.textDim, fontSize = 10.sp,
                            letterSpacing = 4.sp, fontFamily = FontFamily.Monospace)
                    }
                }
            }
            items(messages.size, key = { "${it}_${messages[it].timestamp}_${messages[it].role}" }) { i ->
                MessageCard(messages[i])
            }
            if (isBusy) { item { AgentIndicator(agentState) } }
        }

        // Input bar
        InputBar(inputText, { inputText = it },
            onSend = {
                if (inputText.isNotBlank() && connectionState == ConnectionState.CONNECTED) {
                    jarvis.send(inputText.trim()); inputText = ""; focusManager.clearFocus()
                }
            },
            onVoiceClick = onVoiceClick,
            onCancel = { jarvis.cancel() },
            isBusy = isBusy,
            isConnected = connectionState == ConnectionState.CONNECTED
        )
    }
}

// ---------------------------------------------------------------------------
// Message card
// ---------------------------------------------------------------------------

@Composable
fun MessageCard(msg: ChatMessage) {
    val c = LocalPalette.current
    val isUser = msg.role == "user"
    val isStreaming = msg.role == "assistant_streaming"

    Row(Modifier.fillMaxWidth(),
        horizontalArrangement = if (isUser) Arrangement.End else Arrangement.Start) {
        Surface(
            color = if (isUser) c.accent.copy(alpha = 0.06f) else c.surface.copy(alpha = 0.35f),
            shape = RoundedCornerShape(
                topStart = 16.dp, topEnd = 16.dp,
                bottomStart = if (isUser) 16.dp else 4.dp,
                bottomEnd = if (isUser) 4.dp else 16.dp),
            border = BorderStroke(1.dp,
                if (isUser) c.accent.copy(alpha = 0.1f) else c.error.copy(alpha = 0.08f)),
            modifier = Modifier.widthIn(max = 320.dp)
        ) {
            Column(Modifier.padding(12.dp)) {
                if (!isUser) {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Box(Modifier.size(5.dp).clip(CircleShape)
                            .background(if (isStreaming) c.error else c.error.copy(alpha = 0.3f)))
                        Spacer(Modifier.width(6.dp))
                        Text("JARVIS", color = c.error.copy(alpha = 0.5f), fontSize = 7.sp,
                            fontWeight = FontWeight.Black, letterSpacing = 3.sp,
                            fontFamily = FontFamily.Monospace)
                    }
                    Spacer(Modifier.height(5.dp))
                }
                Text(msg.text, color = c.text, fontSize = 14.sp, lineHeight = 20.sp)
            }
        }
    }
}

// ---------------------------------------------------------------------------
// Agent indicator
// ---------------------------------------------------------------------------

@Composable
fun AgentIndicator(state: String) {
    val c = LocalPalette.current
    val sweep by rememberInfiniteTransition(label = "ai").animateFloat(
        0f, 1f, infiniteRepeatable(tween(1500, easing = EaseInOutCubic), RepeatMode.Restart), label = "s"
    )
    Row(Modifier.fillMaxWidth().padding(vertical = 6.dp), horizontalArrangement = Arrangement.Start) {
        Surface(color = c.surface.copy(alpha = 0.35f), shape = RoundedCornerShape(14.dp),
            border = BorderStroke(1.dp, c.error.copy(alpha = 0.1f))) {
            Row(Modifier.padding(horizontal = 14.dp, vertical = 8.dp),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(5.dp)) {
                repeat(3) { i ->
                    Box(Modifier.size(4.dp).clip(CircleShape)
                        .background(c.error.copy(alpha = ((sweep * 3 - i).coerceIn(0f, 1f)) * 0.8f)))
                }
                Spacer(Modifier.width(4.dp))
                Text(if (state == "thinking") "Processing" else "Executing",
                    color = c.error.copy(alpha = 0.5f), fontSize = 11.sp,
                    fontFamily = FontFamily.Monospace)
            }
        }
    }
}

// ---------------------------------------------------------------------------
// Input bar
// ---------------------------------------------------------------------------

@Composable
fun InputBar(
    inputText: String, onTextChange: (String) -> Unit,
    onSend: () -> Unit, onVoiceClick: () -> Unit, onCancel: () -> Unit,
    isBusy: Boolean, isConnected: Boolean
) {
    val c = LocalPalette.current
    Surface(color = c.surface.copy(alpha = 0.6f)) {
        Row(
            Modifier.padding(horizontal = 12.dp, vertical = 8.dp).navigationBarsPadding(),
            verticalAlignment = Alignment.CenterVertically
        ) {
            Box(
                Modifier.size(42.dp).clip(CircleShape)
                    .background(c.error.copy(alpha = 0.06f))
                    .border(1.dp, c.error.copy(alpha = 0.2f), CircleShape)
                    .clickable(onClick = onVoiceClick),
                contentAlignment = Alignment.Center
            ) { Icon(Icons.Default.Mic, "Voice", Modifier.size(18.dp), tint = c.error.copy(alpha = 0.8f)) }

            Spacer(Modifier.width(8.dp))
            OutlinedTextField(
                value = inputText, onValueChange = onTextChange,
                modifier = Modifier.weight(1f),
                placeholder = { Text("Command...", color = c.textDim.copy(alpha = 0.3f), fontSize = 13.sp) },
                colors = OutlinedTextFieldDefaults.colors(
                    focusedTextColor = c.text, unfocusedTextColor = c.text,
                    focusedBorderColor = c.accent.copy(alpha = 0.25f),
                    unfocusedBorderColor = c.textDim.copy(alpha = 0.1f),
                    cursorColor = c.accent,
                    focusedContainerColor = c.bg.copy(alpha = 0.4f),
                    unfocusedContainerColor = c.bg.copy(alpha = 0.2f)),
                shape = RoundedCornerShape(22.dp), singleLine = false, maxLines = 4,
                textStyle = androidx.compose.ui.text.TextStyle(fontSize = 13.sp),
                keyboardOptions = KeyboardOptions(imeAction = ImeAction.Send),
                keyboardActions = KeyboardActions(onSend = { onSend() })
            )
            Spacer(Modifier.width(8.dp))

            if (isBusy) {
                Box(Modifier.size(42.dp).clip(CircleShape)
                    .background(c.error.copy(alpha = 0.1f))
                    .border(1.dp, c.error.copy(alpha = 0.25f), CircleShape)
                    .clickable(onClick = onCancel),
                    contentAlignment = Alignment.Center
                ) { Icon(Icons.Default.Close, "Cancel", Modifier.size(16.dp), tint = c.error) }
            } else {
                val has = inputText.isNotBlank()
                Box(Modifier.size(42.dp).clip(CircleShape)
                    .background(if (has && isConnected) c.accent.copy(alpha = 0.1f) else Color.Transparent)
                    .border(1.dp, if (has && isConnected) c.accent.copy(alpha = 0.25f) else c.textDim.copy(alpha = 0.08f), CircleShape)
                    .clickable(enabled = has && isConnected, onClick = onSend),
                    contentAlignment = Alignment.Center
                ) { Icon(Icons.AutoMirrored.Filled.Send, "Send",
                    Modifier.size(16.dp), tint = if (has && isConnected) c.accent else c.textDim.copy(alpha = 0.2f)) }
            }
        }
    }
}

// ---------------------------------------------------------------------------
// ---------------------------------------------------------------------------
// SCREEN: Brief / Morning Summary
// ---------------------------------------------------------------------------

@Composable
fun BriefScreen(jarvis: JarvisClient, desk: DeskData, weather: WeatherData,
    connectionState: ConnectionState, onBack: () -> Unit) {
    val c = LocalPalette.current
    LaunchedEffect(Unit) { jarvis.requestDesk(); jarvis.requestWeather() }

    ScreenShell("BRIEF", onBack) {
        // Weather summary
        SectionHeader("WEATHER")
        Surface(color = c.surface.copy(alpha = 0.4f), shape = RoundedCornerShape(8.dp),
            border = BorderStroke(1.dp, c.accent.copy(alpha = 0.08f))) {
            Column(Modifier.fillMaxWidth().padding(12.dp)) {
                if (weather.location.isNotEmpty()) {
                    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                        Text(weather.location, color = c.text, fontSize = 12.sp, fontFamily = FontFamily.Monospace)
                        Text("${weather.temp.toInt()}°", color = c.accent, fontSize = 24.sp, fontWeight = FontWeight.Bold, fontFamily = FontFamily.Monospace)
                    }
                    Spacer(Modifier.height(4.dp))
                    Text(weather.condition, color = c.textDim, fontSize = 11.sp, fontFamily = FontFamily.Monospace)
                    Spacer(Modifier.height(4.dp))
                    Row(horizontalArrangement = Arrangement.spacedBy(16.dp)) {
                        DataChip("FEELS", "${weather.feelsLike.toInt()}°")
                        DataChip("HUMID", "${weather.humidity}%")
                        DataChip("WIND", "${weather.wind.toInt()} km/h ${weather.windDir}")
                        if (weather.aqi > 0) DataChip("AQI", "${weather.aqi}")
                    }
                } else {
                    Text("Loading weather...", color = c.textDim, fontSize = 11.sp, fontFamily = FontFamily.Monospace)
                }
            }
        }
        Spacer(Modifier.height(8.dp))

        // Briefing
        SectionHeader("MORNING BRIEFING")
        if (desk.briefing.isNotEmpty()) {
            Surface(color = c.surface.copy(alpha = 0.3f), shape = RoundedCornerShape(8.dp)) {
                Text(desk.briefing, color = c.text.copy(alpha = 0.8f), fontSize = 13.sp,
                    lineHeight = 20.sp, modifier = Modifier.padding(12.dp))
            }
        } else {
            Text("Ask Jarvis for a morning briefing", color = c.textDim,
                fontSize = 11.sp, fontFamily = FontFamily.Monospace)
        }
        Spacer(Modifier.height(8.dp))

        // Messages summary
        SectionHeader("INBOX", if (desk.unread > 0) "${desk.unread} UNREAD" else null)
        if (desk.messages.isEmpty()) {
            Text("No messages", color = c.textDim, fontSize = 11.sp, fontFamily = FontFamily.Monospace)
        } else {
            desk.messages.take(5).forEach { msg ->
                Surface(color = c.surface.copy(alpha = 0.3f), shape = RoundedCornerShape(6.dp),
                    modifier = Modifier.fillMaxWidth().padding(vertical = 2.dp)) {
                    Column(Modifier.padding(10.dp)) {
                        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                            Text(msg.from, color = if (msg.read) c.textDim else c.text,
                                fontSize = 10.sp, fontWeight = FontWeight.Bold, fontFamily = FontFamily.Monospace,
                                maxLines = 1, modifier = Modifier.weight(1f))
                            Text(msg.at.takeLast(5), color = c.textDim, fontSize = 8.sp, fontFamily = FontFamily.Monospace)
                        }
                        Text(msg.subject, color = c.text.copy(alpha = 0.7f), fontSize = 11.sp,
                            maxLines = 1, overflow = TextOverflow.Ellipsis, fontFamily = FontFamily.Monospace)
                        if (msg.snippet.isNotEmpty()) {
                            Text(msg.snippet, color = c.textDim, fontSize = 10.sp,
                                maxLines = 1, overflow = TextOverflow.Ellipsis)
                        }
                    }
                }
            }
        }
        Spacer(Modifier.height(8.dp))

        // Todos summary
        SectionHeader("TASKS", "${desk.todoDone}/${desk.todoCount}")
        desk.todos.take(5).forEach { todo ->
            Row(Modifier.fillMaxWidth().padding(vertical = 2.dp), verticalAlignment = Alignment.CenterVertically) {
                Icon(if (todo.done) Icons.Default.CheckCircle else Icons.Default.RadioButtonUnchecked,
                    null, Modifier.size(14.dp),
                    tint = if (todo.done) c.success.copy(alpha = 0.5f) else c.accent.copy(alpha = 0.4f))
                Spacer(Modifier.width(8.dp))
                Text(todo.text, color = if (todo.done) c.textDim else c.text,
                    fontSize = 12.sp, fontFamily = FontFamily.Monospace)
            }
        }
    }
}

// ---------------------------------------------------------------------------
// SCREEN: Security
// ---------------------------------------------------------------------------

@Composable
fun SecurityScreen(jarvis: JarvisClient, security: SecurityData,
    connectionState: ConnectionState, onBack: () -> Unit) {
    val c = LocalPalette.current
    LaunchedEffect(Unit) { jarvis.requestAudit() }

    ScreenShell("SECURITY", onBack) {
        // Threat level
        val level = when {
            security.events.any { it.severity == "threat" } -> "HIGH"
            security.events.any { it.severity == "warning" } -> "ELEVATED"
            security.events.any { it.severity == "blocked" } -> "LOW"
            else -> "CLEAR"
        }
        val levelColor = when (level) {
            "HIGH" -> c.error; "ELEVATED" -> c.warn; else -> c.success
        }

        Surface(color = levelColor.copy(alpha = 0.08f), shape = RoundedCornerShape(8.dp),
            border = BorderStroke(1.dp, levelColor.copy(alpha = 0.2f))) {
            Row(Modifier.fillMaxWidth().padding(12.dp), verticalAlignment = Alignment.CenterVertically) {
                Icon(Icons.Default.Shield, null, Modifier.size(24.dp), tint = levelColor)
                Spacer(Modifier.width(12.dp))
                Column {
                    Text("THREAT LEVEL", color = c.textDim, fontSize = 8.sp,
                        letterSpacing = 2.sp, fontFamily = FontFamily.Monospace)
                    Text(level, color = levelColor, fontSize = 18.sp,
                        fontWeight = FontWeight.Black, fontFamily = FontFamily.Monospace, letterSpacing = 4.sp)
                }
                Spacer(Modifier.weight(1f))
                Text("${security.events.size} EVENTS", color = c.textDim,
                    fontSize = 9.sp, fontFamily = FontFamily.Monospace, letterSpacing = 1.sp)
            }
        }
        Spacer(Modifier.height(8.dp))

        // Audit log
        SectionHeader("AUDIT LOG")
        if (security.events.isEmpty()) {
            Text("No security events recorded", color = c.textDim,
                fontSize = 11.sp, fontFamily = FontFamily.Monospace)
        } else {
            security.events.take(20).forEach { evt ->
                val sevColor = when (evt.severity) {
                    "threat" -> c.error; "blocked" -> c.error; "warning" -> c.warn; else -> c.textDim
                }
                Surface(color = c.surface.copy(alpha = 0.3f), shape = RoundedCornerShape(6.dp),
                    modifier = Modifier.fillMaxWidth().padding(vertical = 1.dp)) {
                    Row(Modifier.padding(8.dp), verticalAlignment = Alignment.Top) {
                        Surface(color = sevColor.copy(alpha = 0.15f), shape = RoundedCornerShape(3.dp)) {
                            Text(evt.severity.uppercase().take(4), color = sevColor,
                                fontSize = 7.sp, fontWeight = FontWeight.Bold, fontFamily = FontFamily.Monospace,
                                letterSpacing = 1.sp, modifier = Modifier.padding(horizontal = 4.dp, vertical = 1.dp))
                        }
                        Spacer(Modifier.width(6.dp))
                        Column(Modifier.weight(1f)) {
                            Text(evt.detail, color = c.text.copy(alpha = 0.7f), fontSize = 10.sp,
                                maxLines = 2, overflow = TextOverflow.Ellipsis, fontFamily = FontFamily.Monospace)
                            Text("${evt.category} · ${evt.source}", color = c.textDim,
                                fontSize = 8.sp, fontFamily = FontFamily.Monospace)
                        }
                    }
                }
            }
        }
    }
}

// ---------------------------------------------------------------------------
// SCREEN: Tasks
// ---------------------------------------------------------------------------

@Composable
fun TasksScreen(jarvis: JarvisClient, desk: DeskData,
    connectionState: ConnectionState, onBack: () -> Unit) {
    val c = LocalPalette.current
    var newTask by remember { mutableStateOf("") }
    LaunchedEffect(Unit) { jarvis.requestDesk() }

    ScreenShell("TASKS", onBack) {
        // Stats
        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            StatCard("TOTAL", "${desk.todoCount}", c.accent, Modifier.weight(1f))
            StatCard("DONE", "${desk.todoDone}", c.success, Modifier.weight(1f))
            StatCard("PENDING", "${desk.todoCount - desk.todoDone}", c.warn, Modifier.weight(1f))
        }
        Spacer(Modifier.height(8.dp))

        // Add task
        Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
            OutlinedTextField(
                value = newTask, onValueChange = { newTask = it },
                placeholder = { Text("Add task...", color = c.textDim.copy(alpha = 0.3f), fontSize = 12.sp) },
                modifier = Modifier.weight(1f),
                colors = OutlinedTextFieldDefaults.colors(
                    focusedTextColor = c.text, unfocusedTextColor = c.text,
                    focusedBorderColor = c.accent.copy(alpha = 0.3f),
                    unfocusedBorderColor = c.textDim.copy(alpha = 0.1f),
                    cursorColor = c.accent),
                shape = RoundedCornerShape(8.dp), singleLine = true,
                textStyle = androidx.compose.ui.text.TextStyle(fontSize = 12.sp)
            )
            Spacer(Modifier.width(6.dp))
            IconButton(onClick = {
                if (newTask.isNotBlank()) { jarvis.deskAction("todo_add", text = newTask.trim()); newTask = "" }
            }, Modifier.size(36.dp)) {
                Icon(Icons.Default.Add, "Add", Modifier.size(18.dp), tint = c.accent)
            }
        }
        Spacer(Modifier.height(8.dp))

        // Task list
        SectionHeader("ACTIVE")
        desk.todos.filter { !it.done }.forEach { todo ->
            TaskRow(todo, c) { jarvis.deskAction("todo_done", id = todo.id) }
        }
        Spacer(Modifier.height(8.dp))
        SectionHeader("COMPLETED")
        desk.todos.filter { it.done }.take(10).forEach { todo ->
            TaskRow(todo, c) {}
        }
    }
}

@Composable
fun TaskRow(todo: TodoItem, c: JarvisPalette, onDone: () -> Unit) {
    Surface(color = c.surface.copy(alpha = 0.3f), shape = RoundedCornerShape(6.dp),
        modifier = Modifier.fillMaxWidth().padding(vertical = 1.dp)) {
        Row(Modifier.padding(10.dp).clickable(onClick = onDone),
            verticalAlignment = Alignment.CenterVertically) {
            Icon(if (todo.done) Icons.Default.CheckCircle else Icons.Default.RadioButtonUnchecked,
                null, Modifier.size(16.dp),
                tint = if (todo.done) c.success.copy(alpha = 0.5f) else c.accent.copy(alpha = 0.4f))
            Spacer(Modifier.width(10.dp))
            Column(Modifier.weight(1f)) {
                Text(todo.text, color = if (todo.done) c.textDim else c.text,
                    fontSize = 12.sp, fontFamily = FontFamily.Monospace)
                if (todo.due.isNotEmpty()) {
                    Text("Due: ${todo.due}", color = c.warn, fontSize = 8.sp, fontFamily = FontFamily.Monospace)
                }
            }
        }
    }
}

// ---------------------------------------------------------------------------
// SCREEN: News
// ---------------------------------------------------------------------------

@Composable
fun NewsScreen(jarvis: JarvisClient, newsItems: List<NewsItem>, newsFeeds: Int,
    feedList: List<NewsFeed>, connectionState: ConnectionState, onBack: () -> Unit) {
    val c = LocalPalette.current
    LaunchedEffect(Unit) { jarvis.requestDesk(fresh = true) }

    ScreenShell("NEWS FEED", onBack) {
        if (newsItems.isEmpty()) {
            Column(Modifier.fillMaxWidth().padding(vertical = 40.dp),
                horizontalAlignment = Alignment.CenterHorizontally) {
                Icon(Icons.Default.Newspaper, null, Modifier.size(32.dp), tint = c.textDim.copy(alpha = 0.3f))
                Spacer(Modifier.height(8.dp))
                if (newsFeeds == 0) {
                    Text("No feeds followed yet", color = c.textDim, fontSize = 12.sp, fontFamily = FontFamily.Monospace)
                    Spacer(Modifier.height(8.dp))
                    Text("Follow local headlines, weather and traffic", color = c.textDim.copy(alpha = 0.5f),
                        fontSize = 10.sp, fontFamily = FontFamily.Monospace)
                    Spacer(Modifier.height(12.dp))
                    Surface(onClick = { jarvis.deskAction("feeds_add_local") },
                        color = c.accent.copy(alpha = 0.15f), shape = RoundedCornerShape(6.dp)) {
                        Text("FOLLOW LOCAL NEWS", color = c.accent, fontSize = 11.sp,
                            fontWeight = FontWeight.Bold, fontFamily = FontFamily.Monospace,
                            letterSpacing = 1.sp, modifier = Modifier.padding(horizontal = 16.dp, vertical = 8.dp))
                    }
                } else {
                    Text("No news items yet", color = c.textDim, fontSize = 12.sp, fontFamily = FontFamily.Monospace)
                    Spacer(Modifier.height(8.dp))
                    Surface(onClick = { jarvis.deskAction("feeds_refresh") },
                        color = c.accent.copy(alpha = 0.15f), shape = RoundedCornerShape(6.dp)) {
                        Text("REFRESH FEEDS", color = c.accent, fontSize = 11.sp,
                            fontWeight = FontWeight.Bold, fontFamily = FontFamily.Monospace,
                            letterSpacing = 1.sp, modifier = Modifier.padding(horizontal = 16.dp, vertical = 8.dp))
                    }
                }
            }
        } else {
            // Stats bar
            val byKind = newsItems.groupBy { it.kind }.mapValues { it.value.size }
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                StatCard("TOTAL", "${newsItems.size}", c.accent, Modifier.weight(1f))
                val topKind = byKind.maxByOrNull { it.value }
                StatCard(topKind?.key?.uppercase() ?: "NEWS", "${topKind?.value ?: 0}", c.warn, Modifier.weight(1f))
                val sources = newsItems.map { it.source }.distinct().size
                StatCard("SOURCES", "$sources", c.success, Modifier.weight(1f))
            }
            Spacer(Modifier.height(4.dp))
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.End) {
                Surface(onClick = { jarvis.deskAction("feeds_refresh") },
                    color = Color.Transparent, shape = RoundedCornerShape(4.dp)) {
                    Text("↻ REFRESH", color = c.accent.copy(alpha = 0.6f), fontSize = 9.sp,
                        fontFamily = FontFamily.Monospace, letterSpacing = 1.sp,
                        modifier = Modifier.padding(horizontal = 8.dp, vertical = 4.dp))
                }
            }
            Spacer(Modifier.height(4.dp))

            newsItems.forEach { item ->
                val sevColor = when (item.severity) {
                    "warning" -> c.error; "caution" -> c.warn; else -> c.textDim
                }
                Surface(color = c.surface.copy(alpha = 0.3f), shape = RoundedCornerShape(6.dp),
                    modifier = Modifier.fillMaxWidth().padding(vertical = 2.dp)) {
                    Column(Modifier.padding(10.dp)) {
                        Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
                            if (item.severity != "info") {
                                Surface(color = sevColor.copy(alpha = 0.15f), shape = RoundedCornerShape(3.dp),
                                    modifier = Modifier.padding(end = 6.dp)) {
                                    Text(item.severity.uppercase().take(4), color = sevColor,
                                        fontSize = 7.sp, fontWeight = FontWeight.Bold, fontFamily = FontFamily.Monospace,
                                        letterSpacing = 1.sp, modifier = Modifier.padding(horizontal = 3.dp, vertical = 1.dp))
                                }
                            }
                            Text(item.title, color = c.text, fontSize = 12.sp,
                                fontWeight = FontWeight.Medium, maxLines = 2, overflow = TextOverflow.Ellipsis,
                                modifier = Modifier.weight(1f))
                        }
                        if (item.summary.isNotEmpty()) {
                            Spacer(Modifier.height(3.dp))
                            Text(item.summary, color = c.textDim.copy(alpha = 0.6f), fontSize = 10.sp,
                                maxLines = 2, overflow = TextOverflow.Ellipsis)
                        }
                        Spacer(Modifier.height(3.dp))
                        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                            Text(item.source, color = c.accent.copy(alpha = 0.5f),
                                fontSize = 9.sp, fontFamily = FontFamily.Monospace, maxLines = 1,
                                modifier = Modifier.weight(1f))
                            Text(item.time.takeLast(5), color = c.textDim,
                                fontSize = 8.sp, fontFamily = FontFamily.Monospace)
                        }
                    }
                }
            }

            // Sources section
            if (feedList.isNotEmpty()) {
                Spacer(Modifier.height(12.dp))
                var showSources by remember { mutableStateOf(false) }
                Surface(onClick = { showSources = !showSources },
                    color = c.surface.copy(alpha = 0.2f), shape = RoundedCornerShape(6.dp),
                    modifier = Modifier.fillMaxWidth()) {
                    Row(Modifier.padding(10.dp).fillMaxWidth(),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically) {
                        Text("SOURCES · ${feedList.size}", color = c.accent, fontSize = 10.sp,
                            fontWeight = FontWeight.Bold, fontFamily = FontFamily.Monospace, letterSpacing = 1.sp)
                        Text(if (showSources) "▲" else "▼", color = c.textDim, fontSize = 10.sp)
                    }
                }
                if (showSources) {
                    Spacer(Modifier.height(4.dp))
                    feedList.forEach { feed ->
                        val hasError = feed.error.isNotEmpty()
                        Surface(color = c.surface.copy(alpha = 0.15f), shape = RoundedCornerShape(4.dp),
                            modifier = Modifier.fillMaxWidth().padding(vertical = 1.dp)) {
                            Row(Modifier.padding(horizontal = 10.dp, vertical = 5.dp).fillMaxWidth(),
                                horizontalArrangement = Arrangement.SpaceBetween,
                                verticalAlignment = Alignment.CenterVertically) {
                                Text(feed.name, color = if (hasError) c.error.copy(alpha = 0.6f) else c.text,
                                    fontSize = 10.sp, fontFamily = FontFamily.Monospace, maxLines = 1,
                                    overflow = TextOverflow.Ellipsis, modifier = Modifier.weight(1f))
                                Text("${feed.items}", color = if (feed.items > 0) c.success else c.textDim,
                                    fontSize = 9.sp, fontFamily = FontFamily.Monospace)
                            }
                        }
                    }
                }
            }
        }
    }
}

// ---------------------------------------------------------------------------
// SCREEN: Health / System
// ---------------------------------------------------------------------------

@Composable
fun HealthScreen(jarvis: JarvisClient, weather: WeatherData,
    connectionState: ConnectionState, onBack: () -> Unit) {
    val c = LocalPalette.current
    LaunchedEffect(Unit) { jarvis.requestWeather() }

    ScreenShell("HEALTH & SYSTEM", onBack) {
        // Weather / Environment
        SectionHeader("ENVIRONMENT")
        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(6.dp)) {
            StatCard("TEMP", "${weather.temp.toInt()}°C", c.accent, Modifier.weight(1f))
            StatCard("HUMID", "${weather.humidity}%", c.accent, Modifier.weight(1f))
            StatCard("AQI", if (weather.aqi > 0) "${weather.aqi}" else "--",
                when { weather.aqi > 150 -> c.error; weather.aqi > 100 -> c.warn; else -> c.success },
                Modifier.weight(1f))
        }
        Spacer(Modifier.height(6.dp))
        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(6.dp)) {
            StatCard("WIND", "${weather.wind.toInt()} km/h", c.accent, Modifier.weight(1f))
            StatCard("SUNRISE", weather.sunrise.takeLast(5).ifEmpty { "--:--" }, c.warn, Modifier.weight(1f))
            StatCard("SUNSET", weather.sunset.takeLast(5).ifEmpty { "--:--" }, c.error, Modifier.weight(1f))
        }
        Spacer(Modifier.height(10.dp))

        // System vitals
        SectionHeader("SYSTEM VITALS")
        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(6.dp)) {
            StatCard("UPLINK", if (connectionState == ConnectionState.CONNECTED) "ACTIVE" else "DOWN",
                if (connectionState == ConnectionState.CONNECTED) c.success else c.error, Modifier.weight(1f))
            StatCard("PROTO", "WSv1", c.accent, Modifier.weight(1f))
            StatCard("PORT", "47821", c.accent, Modifier.weight(1f))
        }
        Spacer(Modifier.height(10.dp))

        // Air quality detail
        if (weather.aqi > 0) {
            SectionHeader("AIR QUALITY")
            Surface(color = c.surface.copy(alpha = 0.3f), shape = RoundedCornerShape(8.dp)) {
                Column(Modifier.fillMaxWidth().padding(12.dp)) {
                    Text("US AQI: ${weather.aqi} — ${weather.aqiLabel}", color = c.text,
                        fontSize = 12.sp, fontFamily = FontFamily.Monospace)
                    if (weather.aqi > 100) {
                        Spacer(Modifier.height(4.dp))
                        Text("⚠ Sensitive individuals may want to limit outdoor exertion",
                            color = c.warn, fontSize = 10.sp, fontFamily = FontFamily.Monospace)
                    }
                }
            }
        }
    }
}

// ---------------------------------------------------------------------------
// Shared screen components
// ---------------------------------------------------------------------------

@Composable
fun ScreenShell(title: String, onBack: () -> Unit, content: @Composable ColumnScope.() -> Unit) {
    val c = LocalPalette.current
    Column(Modifier.fillMaxSize().statusBarsPadding().navigationBarsPadding()) {
        // Top bar
        Surface(color = c.surface.copy(alpha = 0.5f)) {
            Row(Modifier.fillMaxWidth().padding(horizontal = 8.dp, vertical = 6.dp),
                verticalAlignment = Alignment.CenterVertically) {
                IconButton(onClick = onBack, Modifier.size(32.dp)) {
                    Icon(Icons.Default.ArrowBack, "Back", Modifier.size(18.dp), tint = c.accent)
                }
                Text(title, color = c.error, fontSize = 12.sp, fontWeight = FontWeight.Black,
                    letterSpacing = 3.sp, fontFamily = FontFamily.Monospace)
            }
        }
        Column(
            Modifier.weight(1f).verticalScroll(rememberScrollState())
                .padding(horizontal = 12.dp, vertical = 8.dp),
            content = content
        )
    }
}

@Composable
fun SectionHeader(title: String, aside: String? = null) {
    val c = LocalPalette.current
    Row(Modifier.fillMaxWidth().padding(vertical = 4.dp),
        horizontalArrangement = Arrangement.SpaceBetween,
        verticalAlignment = Alignment.CenterVertically) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            Box(Modifier.size(4.dp).clip(CircleShape).background(c.error))
            Spacer(Modifier.width(6.dp))
            Text(title, color = c.error, fontSize = 8.sp, fontWeight = FontWeight.Black,
                letterSpacing = 3.sp, fontFamily = FontFamily.Monospace)
        }
        if (aside != null) {
            Text(aside, color = c.textDim, fontSize = 8.sp, letterSpacing = 1.sp, fontFamily = FontFamily.Monospace)
        }
    }
}

@Composable
fun DataChip(label: String, value: String) {
    val c = LocalPalette.current
    Column(horizontalAlignment = Alignment.CenterHorizontally) {
        Text(label, color = c.textDim, fontSize = 7.sp, letterSpacing = 1.sp, fontFamily = FontFamily.Monospace)
        Text(value, color = c.accent, fontSize = 10.sp, fontWeight = FontWeight.Bold, fontFamily = FontFamily.Monospace)
    }
}

@Composable
fun StatCard(label: String, value: String, color: Color, modifier: Modifier = Modifier) {
    val c = LocalPalette.current
    Surface(color = c.surface.copy(alpha = 0.4f), shape = RoundedCornerShape(8.dp),
        border = BorderStroke(1.dp, color.copy(alpha = 0.1f)), modifier = modifier) {
        Column(Modifier.padding(10.dp), horizontalAlignment = Alignment.CenterHorizontally) {
            Text(value, color = color, fontSize = 14.sp, fontWeight = FontWeight.Bold, fontFamily = FontFamily.Monospace)
            Spacer(Modifier.height(2.dp))
            Text(label, color = c.textDim, fontSize = 7.sp, letterSpacing = 2.sp, fontFamily = FontFamily.Monospace)
        }
    }
}

// ---------------------------------------------------------------------------
// Connection Settings Sheet
// ---------------------------------------------------------------------------

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ConnectionSettingsSheet(
    currentHost: String, currentPort: Int, connectionState: ConnectionState,
    onDismiss: () -> Unit, onConnect: (String, Int) -> Unit
) {
    val c = LocalPalette.current
    var host by remember { mutableStateOf(currentHost) }
    var portText by remember { mutableStateOf(currentPort.toString()) }
    val sheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true)

    ModalBottomSheet(onDismissRequest = onDismiss, sheetState = sheetState,
        containerColor = c.surface,
        dragHandle = {
            Box(Modifier.padding(vertical = 12.dp).size(32.dp, 4.dp)
                .clip(RoundedCornerShape(2.dp)).background(c.textDim.copy(alpha = 0.4f)))
        }
    ) {
        Column(Modifier.fillMaxWidth().padding(horizontal = 24.dp).padding(bottom = 32.dp),
            verticalArrangement = Arrangement.spacedBy(16.dp)) {
            Text("CONNECTION", color = c.error, fontSize = 14.sp,
                fontWeight = FontWeight.Black, letterSpacing = 3.sp, fontFamily = FontFamily.Monospace)
            Row(verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Box(Modifier.size(8.dp).clip(CircleShape).background(when (connectionState) {
                    ConnectionState.CONNECTED -> c.success
                    ConnectionState.CONNECTING -> c.warn; else -> c.error }))
                Text(when (connectionState) {
                    ConnectionState.CONNECTED -> "Connected"
                    ConnectionState.CONNECTING -> "Connecting..."
                    ConnectionState.ERROR -> "Connection error"
                    ConnectionState.DISCONNECTED -> "Disconnected" },
                    color = c.text, fontSize = 13.sp)
            }
            OutlinedTextField(value = host, onValueChange = { host = it },
                label = { Text("Host / IP Address", color = c.textDim) },
                modifier = Modifier.fillMaxWidth(), singleLine = true,
                colors = OutlinedTextFieldDefaults.colors(
                    focusedTextColor = c.text, unfocusedTextColor = c.text,
                    focusedBorderColor = c.accent, unfocusedBorderColor = c.textDim.copy(alpha = 0.3f),
                    cursorColor = c.accent, focusedContainerColor = c.bg, unfocusedContainerColor = c.bg,
                    focusedLabelColor = c.accent, unfocusedLabelColor = c.textDim),
                shape = RoundedCornerShape(12.dp))
            OutlinedTextField(value = portText, onValueChange = { portText = it.filter { ch -> ch.isDigit() } },
                label = { Text("Port", color = c.textDim) },
                modifier = Modifier.fillMaxWidth(), singleLine = true,
                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                colors = OutlinedTextFieldDefaults.colors(
                    focusedTextColor = c.text, unfocusedTextColor = c.text,
                    focusedBorderColor = c.accent, unfocusedBorderColor = c.textDim.copy(alpha = 0.3f),
                    cursorColor = c.accent, focusedContainerColor = c.bg, unfocusedContainerColor = c.bg,
                    focusedLabelColor = c.accent, unfocusedLabelColor = c.textDim),
                shape = RoundedCornerShape(12.dp))
            Text("LAN, Tailscale, or any IP your Jarvis PC is reachable on.",
                color = c.textDim, fontSize = 12.sp, lineHeight = 16.sp)
            Button(onClick = { onConnect(host.trim().ifEmpty { "192.168.29.250" },
                portText.toIntOrNull() ?: 47821) },
                modifier = Modifier.fillMaxWidth().height(48.dp),
                shape = RoundedCornerShape(12.dp),
                colors = ButtonDefaults.buttonColors(containerColor = c.error)) {
                Text(if (connectionState == ConnectionState.CONNECTING) "LINKING..." else "CONNECT",
                    color = Color.White, fontWeight = FontWeight.Bold,
                    letterSpacing = 2.sp, fontFamily = FontFamily.Monospace)
            }
        }
    }
}
