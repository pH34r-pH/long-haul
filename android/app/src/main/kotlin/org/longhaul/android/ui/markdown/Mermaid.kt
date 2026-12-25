package org.longhaul.android.ui.markdown

import android.annotation.SuppressLint
import android.content.Context
import android.graphics.Color
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.systemBarsPadding
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.unit.dp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties
import org.json.JSONObject
import org.longhaul.android.ui.theme.Sharp
import org.longhaul.android.ui.theme.Size
import org.longhaul.android.ui.theme.Space

private const val PAGE = "file:///android_asset/mermaid/diagram.html"
private const val INLINE_LIMIT = 420
private const val PENDING_HEIGHT = 160

private data class Diagram(val source: String, val dark: Boolean, val zoom: Boolean)

/** A Mermaid diagram, drawn on the device. Tapping it opens a full screen view that can be zoomed. */
@Composable
internal fun MermaidDiagram(source: String) {
    val dark = isSystemInDarkTheme()
    var height by rememberSaveable(source) { mutableIntStateOf(0) }
    var failed by remember(source) { mutableStateOf(false) }
    var expanded by rememberSaveable(source) { mutableStateOf(false) }
    if (failed) {
        CodeBlock(source, "mermaid · couldn’t be drawn")
        return
    }
    val shown = if (height == 0) PENDING_HEIGHT else height.coerceAtMost(INLINE_LIMIT)
    Box(Modifier.fillMaxWidth().height(shown.dp).clip(Sharp).background(MaterialTheme.colorScheme.surfaceContainer)
        .border(Size.rail, MaterialTheme.colorScheme.outlineVariant, Sharp)) {
        DiagramView(Diagram(source, dark, zoom = false), Modifier.fillMaxSize()) { if (it == null) failed = true else height = it }
        if (height == 0) {
            Text("Drawing diagram…", style = MaterialTheme.typography.bodySmall, modifier = Modifier.align(Alignment.Center),
                color = MaterialTheme.colorScheme.onSurfaceVariant)
        }
        // The page itself takes no touches here, so the transcript keeps scrolling over it.
        Box(Modifier.fillMaxSize().clickable(onClickLabel = "Open diagram") { expanded = true })
    }
    if (expanded) FullDiagram(Diagram(source, dark, zoom = true)) { expanded = false }
}

@Composable
private fun FullDiagram(diagram: Diagram, close: () -> Unit) {
    Dialog(onDismissRequest = close, properties = DialogProperties(usePlatformDefaultWidth = false)) {
        Column(Modifier.fillMaxSize().background(MaterialTheme.colorScheme.background).systemBarsPadding()) {
            TextButton(onClick = close, shape = Sharp, modifier = Modifier.padding(horizontal = Space.base).heightIn(min = Size.touch)) {
                Text("Close")
            }
            DiagramView(diagram, Modifier.fillMaxWidth().weight(1f)) {}
        }
    }
}

@Composable
private fun DiagramView(diagram: Diagram, modifier: Modifier, drawn: (Int?) -> Unit) {
    key(diagram) {
        AndroidView(modifier = modifier, onRelease = WebView::destroy, factory = { diagramWebView(it, diagram, drawn) })
    }
}

/**
 * A web view that only ever shows the bundled page. Diagram source is untrusted, so the page has no network,
 * no way back into the app and runs Mermaid in strict mode. It reports its height through its title.
 */
@SuppressLint("SetJavaScriptEnabled")
private fun diagramWebView(context: Context, diagram: Diagram, drawn: (Int?) -> Unit) = WebView(context).apply {
    setBackgroundColor(Color.TRANSPARENT)
    settings.javaScriptEnabled = true
    settings.blockNetworkLoads = true
    settings.allowFileAccess = false
    settings.allowContentAccess = false
    settings.builtInZoomControls = diagram.zoom
    settings.displayZoomControls = false
    settings.setSupportZoom(diagram.zoom)
    webViewClient = object : WebViewClient() {
        override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest) = true

        override fun onPageFinished(view: WebView, url: String) {
            val fit = if (diagram.zoom) 0 else INLINE_LIMIT
            view.evaluateJavascript("draw(${JSONObject.quote(diagram.source)}, ${diagram.dark}, $fit)", null)
        }
    }
    webChromeClient = object : WebChromeClient() {
        override fun onReceivedTitle(view: WebView, title: String) {
            if (title == "failed") drawn(null)
            else if (title.startsWith("height:")) title.removePrefix("height:").toIntOrNull()?.let(drawn)
        }
    }
    loadUrl(PAGE)
}
