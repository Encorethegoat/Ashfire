# AshFire 4x4 Android Home Screen Widget

Because Android home screen widgets require a native `AppWidgetProvider`, this folder contains the ready-to-drop Kotlin and XML files to add the **4x4 Dark Neo-Brutalism Widget** to your Android Studio or Flutter Android wrapper (`android/app/src/main/`).

## Files Included
- `AshFireWidgetProvider.kt` — Fetches live JSON from `/api/widget/summary?token=...` and updates all 4 cells (Next Class, Attendance, Assignment, Class/Section) every 30 minutes or on tap.
- `res/layout/widget_ashfire_4x4.xml` — 4x4 Dark Neo-Brutalism grid layout.
- `res/xml/ashfire_widget_info.xml` — Android 4x4 widget metadata (`250dp x 250dp`, `targetCellWidth="4"`, `targetCellHeight="4"`).
- `res/drawable/*.xml` — Crisp border & color shapes for the 4 cells.
- `AndroidManifest_snippet.xml` — Manifest receiver registration.

## Quick Setup
1. Sign in to AshFire and open `/widget` to copy your personal **Widget Feed URL**.
2. Paste it into `WIDGET_API_URL` inside `AshFireWidgetProvider.kt`.
3. Copy `AshFireWidgetProvider.kt` and `res/` into your Android project's `app/src/main/` directory and merge `AndroidManifest_snippet.xml`.
4. Build and install the APK, then long-press your Android home screen → **Widgets** → add **AshFire 4x4**.
