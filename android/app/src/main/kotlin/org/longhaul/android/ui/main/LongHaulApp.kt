package org.longhaul.android.ui.main

import androidx.activity.compose.BackHandler
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.consumeWindowInsets
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.NavigationRail
import androidx.compose.material3.NavigationRailItem
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.material3.VerticalDivider
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.lifecycle.compose.LifecycleResumeEffect
import org.longhaul.android.ui.theme.LhIcons
import org.longhaul.android.ui.theme.Size

private enum class Tab(val label: String, val icon: ImageVector) {
    Work("Work", LhIcons.Work), Fleet("Fleet", LhIcons.Fleet), Phone("This phone", LhIcons.Phone),
}

@Composable
internal fun LongHaulApp(
    work: WorkViewModel, fleet: FleetViewModel, updates: UpdateViewModel, flash: FlashViewModel, deploy: DeployViewModel,
) {
    var tab by rememberSaveable { mutableStateOf(Tab.Work) }
    LifecycleResumeEffect(tab) {
        work.setVisible(tab == Tab.Work)
        fleet.setVisible(tab == Tab.Fleet)
        flash.setForeground(true)
        onPauseOrDispose { work.setVisible(false); fleet.setVisible(false); flash.setForeground(false) }
    }
    LifecycleResumeEffect(updates) {
        updates.onForeground()
        onPauseOrDispose {}
    }
    val connected = work.connection == Connection.Connected
    BackHandler(enabled = tab == Tab.Work && connected && work.route != Route.Inbox, onBack = work::back)
    BackHandler(enabled = tab != Tab.Work) { tab = Tab.Work }
    BoxWithConstraints(Modifier.fillMaxSize().background(MaterialTheme.colorScheme.background)) {
        val rail = maxWidth >= Size.medium
        val split = maxWidth >= Size.expanded && tab == Tab.Work && connected
        // Full-screen detail takes the whole height; the tab bar returns with the inbox.
        val listLevel = tab != Tab.Work || !connected || work.route == Route.Inbox
        LaunchedEffect(split) { work.showListBesideDetail(split) }
        Scaffold(bottomBar = { if (listLevel && !rail) TabBar(tab) { tab = it } }) { insets ->
            Row(Modifier.fillMaxSize().padding(insets).consumeWindowInsets(insets).imePadding()) {
                if (rail) {
                    TabRail(tab) { tab = it }
                    VerticalRail()
                }
                Column(Modifier.weight(1f).fillMaxHeight(), horizontalAlignment = Alignment.CenterHorizontally) {
                    // The This phone tab has the full update card, so the notice would only repeat it there.
                    if (tab != Tab.Phone && (listLevel || split) && updates.announced) UpdateNotice(updates) { work.sending }
                    when (tab) {
                        Tab.Work -> if (split) WorkPanes(work) else Pane { WorkTab(work) }
                        Tab.Fleet -> Pane { FleetScreen(fleet, flash, deploy) }
                        Tab.Phone -> Pane { PhoneScreen(updates, { work.sending }, flash) }
                    }
                }
            }
        }
    }
}

@Composable
private fun ColumnScope.Pane(content: @Composable () -> Unit) {
    Box(Modifier.weight(1f).widthIn(max = Size.content).fillMaxSize()) { content() }
}

@Composable
private fun WorkTab(work: WorkViewModel) {
    if (work.connection != Connection.Connected) {
        ConnectScreen(work)
        return
    }
    if (work.route == Route.Inbox) InboxScreen(work) else WorkDetail(work)
}

@Composable
private fun WorkDetail(work: WorkViewModel) {
    when (work.route) {
        Route.Inbox -> NewWorkScreen(work)
        Route.Thread -> ThreadScreen(work)
        Route.Form -> WorkflowScreen(work)
        Route.Settings -> SettingsScreen(work)
    }
}

/** List-detail: threads stay on the left while the right pane shows one of them, or a place to start new work. */
@Composable
private fun ColumnScope.WorkPanes(work: WorkViewModel) {
    Row(Modifier.weight(1f).fillMaxSize()) {
        Box(Modifier.width(Size.listPane).fillMaxHeight()) { InboxList(work) }
        VerticalRail()
        Box(Modifier.weight(1f).fillMaxHeight(), contentAlignment = Alignment.TopCenter) {
            Box(Modifier.widthIn(max = Size.content).fillMaxSize()) { WorkDetail(work) }
        }
    }
}

@Composable
private fun VerticalRail() {
    VerticalDivider(thickness = Size.rail, color = MaterialTheme.colorScheme.outlineVariant)
}

@Composable
private fun TabBar(current: Tab, select: (Tab) -> Unit) {
    Column {
        Rail()
        NavigationBar {
            for (item in Tab.entries) {
                NavigationBarItem(
                    selected = current == item, onClick = { select(item) },
                    icon = { Icon(item.icon, contentDescription = null) }, label = { Text(item.label) },
                )
            }
        }
    }
}

@Composable
private fun TabRail(current: Tab, select: (Tab) -> Unit) {
    NavigationRail(containerColor = MaterialTheme.colorScheme.surfaceContainer) {
        for (item in Tab.entries) {
            NavigationRailItem(
                selected = current == item, onClick = { select(item) },
                icon = { Icon(item.icon, contentDescription = null) }, label = { Text(item.label) },
            )
        }
    }
}
