package com.ashfire.portal

import android.app.PendingIntent
import android.appwidget.AppWidgetManager
import android.appwidget.AppWidgetProvider
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.widget.RemoteViews
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.Executors

class AshFireWidgetProvider : AppWidgetProvider() {

    companion object {
        // Paste your personal Widget Feed URL copied from /widget in AshFire
        private const val WIDGET_API_URL = "https://clapper-sierra-audio.ngrok-free.dev/api/widget/summary?token=PASTE_YOUR_TOKEN"
        private const val APP_DASHBOARD_URL = "https://clapper-sierra-audio.ngrok-free.dev/dashboard"
        private const val ACTION_REFRESH = "com.ashfire.portal.ACTION_WIDGET_REFRESH"
        private val executor = Executors.newSingleThreadExecutor()
    }

    override fun onUpdate(context: Context, appWidgetManager: AppWidgetManager, appWidgetIds: IntArray) {
        for (id in appWidgetIds) {
            fetchAndRender(context, appWidgetManager, id)
        }
    }

    override fun onReceive(context: Context, intent: Intent) {
        super.onReceive(context, intent)
        if (intent.action == ACTION_REFRESH) {
            val mgr = AppWidgetManager.getInstance(context)
            val ids = mgr.getAppWidgetIds(ComponentName(context, AshFireWidgetProvider::class.java))
            onUpdate(context, mgr, ids)
        }
    }

    private fun fetchAndRender(context: Context, mgr: AppWidgetManager, widgetId: Int) {
        executor.execute {
            val views = RemoteViews(context.packageName, R.layout.widget_ashfire_4x4)

            // Tap header to refresh widget
            val refreshIntent = Intent(context, AshFireWidgetProvider::class.java).apply { action = ACTION_REFRESH }
            val refreshPending = PendingIntent.getBroadcast(
                context, 0, refreshIntent, PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
            )
            views.setOnClickPendingIntent(R.id.tv_updated, refreshPending)

            // Tap widget body to open AshFire dashboard
            val openIntent = Intent(Intent.ACTION_VIEW, Uri.parse(APP_DASHBOARD_URL))
            val openPending = PendingIntent.getActivity(
                context, 1, openIntent, PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
            )
            views.setOnClickPendingIntent(R.id.widget_root, openPending)

            try {
                val conn = (URL(WIDGET_API_URL).openConnection() as HttpURLConnection).apply {
                    connectTimeout = 8000
                    readTimeout = 8000
                    setRequestProperty("ngrok-skip-browser-warning", "true")
                }
                val body = conn.inputStream.bufferedReader().use { it.readText() }
                val json = JSONObject(body)

                val nc = json.optJSONObject("nextClass")
                val asgn = json.optJSONObject("assignment")

                views.setTextViewText(R.id.tv_updated, json.optString("updatedAt", "Synced"))
                views.setTextViewText(R.id.tv_next_code, nc?.optString("subjectCode", "-") ?: "-")
                views.setTextViewText(R.id.tv_next_name, nc?.optString("subjectName", "No class") ?: "No class")
                views.setTextViewText(R.id.tv_next_time, nc?.optString("schedule", "-") ?: "-")

                val pct = json.optDouble("attendancePct", 0.0)
                views.setTextViewText(R.id.tv_att_pct, String.format("%.1f%%", pct))
                views.setTextViewText(
                    R.id.tv_att_sub,
                    "${json.optInt("present", 0)} / ${json.optInt("conducted", 0)} sessions"
                )

                val pending = asgn?.optInt("pendingCount", 0) ?: 0
                views.setTextViewText(R.id.tv_asgn_title, asgn?.optString("title", "No pending tasks") ?: "None")
                views.setTextViewText(
                    R.id.tv_asgn_due,
                    if (pending > 0) "$pending pending" else "All caught up"
                )

                views.setTextViewText(R.id.tv_section, "SEC ${json.optString("section", "-")}")
                views.setTextViewText(R.id.tv_class_meta, "${json.optInt("coursesCount", 0)} courses")
            } catch (e: Exception) {
                views.setTextViewText(R.id.tv_updated, "Offline")
            }

            mgr.updateAppWidget(widgetId, views)
        }
    }
}
