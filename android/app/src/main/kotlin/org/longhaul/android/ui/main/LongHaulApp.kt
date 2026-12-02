package org.longhaul.android.ui.main

import androidx.activity.compose.BackHandler
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.consumeWindowInsets
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.widthIn
import androidx.compose.material3.Icon
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.LifecycleResumeEffect
import org.longhaul.android.ui.theme.LhIcons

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
    val connected = work.connection == Connection.Connected
    BackHandler(enabled = tab == Tab.Work && connected && work.route != Route.Inbox, onBack = work::back)
    BackHandler(enabled = tab != Tab.Work) { tab = Tab.Work }
    // Detail screens take the whole height; the tab bar returns with the inbox.
    val showTabs = tab != Tab.Work || !connected || work.route == Route.Inbox
    Scaffold(bottomBar = { if (showTabs) TabBar(tab) { tab = it } }) { insets ->
        Box(Modifier.fillMaxSize().padding(insets).consumeWindowInsets(insets).imePadding(), contentAlignment = Alignment.TopCenter) {
            Box(Modifier.widthIn(max = 740.dp).fillMaxSize()) {
                when (tab) {
                    Tab.Work -> WorkTab(work)
                    Tab.Fleet -> FleetScreen(fleet, flash, deploy)
                    Tab.Phone -> PhoneScreen(updates, work.sending, flash)
                }
            }
        }
    }
}

@Composable
private fun WorkTab(work: WorkViewModel) {
    if (work.connection != Connection.Connected) {
        ConnectScreen(work)
        return
    }
    when (work.route) {
        Route.Inbox -> InboxScreen(work)
        Route.Thread -> ThreadScreen(work)
        Route.Form -> WorkflowScreen(work)
        Route.Settings -> SettingsScreen(work)
    }
}

@Composable
private fun TabBar(current: Tab, select: (Tab) -> Unit) {
    NavigationBar {
        for (item in Tab.entries) {
            NavigationBarItem(
                selected = current == item, onClick = { select(item) },
                icon = { Icon(item.icon, contentDescription = null) }, label = { Text(item.label) },
            )
        }
    }
}
