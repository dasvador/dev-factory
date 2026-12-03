# Flutter Development Comprehensive Guide

This guide contains essential guidelines that must be followed when developing Flutter/React Native mobile projects.

---

# Part 1: Platform Setup

## 🔴 Mandatory Checks Before Starting Work (Flutter Projects)

### 1. Check Project Type
- **Flutter**: Verify that `pubspec.yaml` file exists

### 2. Create Platform Directories (MANDATORY)

The following files must exist for app build and testing:
- **iOS**: `ios/Runner.xcodeproj/project.pbxproj`
- **Android**: `android/app/build.gradle`

If any platform directory is missing, create both iOS and Android platforms using:

```bash
# Create iOS and Android platforms if they don't exist
flutter create --platforms=ios,android .
```

⚠️ **IMPORTANT**: Skipping this step will make app execution, building, and testing impossible.

### 3. Bundle ID Consistency (CRITICAL!) ⚠️

**MANDATORY Rule: The Bundle ID for iOS and Android must be set identically!**

- **Bundle ID Format**: `com.factory.prototype{projectId}` (fixed)
  - Correct example: `com.factory.prototype123` (same for both iOS and Android)
  - Incorrect example: iOS `com.factory.prototype123` ≠ Android `com.factory.prototype_123`

**Reason:**
- Tests use only one `appId`
- If iOS and Android differ, test files will only work on one platform
- This is essential for maintaining project consistency

**How to Verify:**
- iOS: Check `PRODUCT_BUNDLE_IDENTIFIER` in `ios/Runner.xcodeproj/project.pbxproj`
- Android: Check `applicationId` in `android/app/build.gradle` or `build.gradle.kts`

If they differ, change one to match the other.

### 4. MainActivity Path Configuration (Android) ⚠️

**IMPORTANT: Preventing MainActivity ClassNotFoundException When Changing Package Names**

#### Problem Scenario
- `java.lang.RuntimeException: Unable to instantiate activity` when running the app
- `ClassNotFoundException: Didn't find class "com.factory.prototype39.MainActivity"`
- AndroidManifest.xml not updated after package name change

#### Cause
When using a relative path (`.MainActivity`) in AndroidManifest.xml:
- The class path is resolved based on `namespace`/`applicationId`
- Errors occur when `namespace` and the actual MainActivity file path differ

#### ✅ Correct Configuration Method

**1. AndroidManifest.xml - Use Absolute Path (Recommended)**
```xml
<!-- android/app/src/main/AndroidManifest.xml -->
<activity
    android:name="com.factory.prototype39.MainActivity"  <!-- ✅ Absolute path -->
    android:launchMode="singleTop"
    ...>
</activity>

<!-- ❌ Do not use relative path -->
<activity android:name=".MainActivity">  <!-- Error when namespace changes! -->
```

**2. build.gradle - Verify namespace and applicationId Match**
```gradle
// android/app/build.gradle
android {
    namespace = "com.factory.prototype39"  // namespace
    defaultConfig {
        applicationId = "com.factory.prototype39"  // Must be identical
    }
}
```

**3. Verify MainActivity File Path**

The file path must match the package name (`com.factory.prototype39`):
- Kotlin: `android/app/src/main/kotlin/com/factory/prototype39/MainActivity.kt`
- Java: `android/app/src/main/java/com/factory/prototype39/MainActivity.kt`

#### Package Name Change Checklist
- [ ] Change `namespace` and `applicationId` in `build.gradle`
- [ ] Change `android:name` in `AndroidManifest.xml` to **absolute path**
- [ ] Verify MainActivity file is in the correct path
- [ ] Verify the `package` declaration inside MainActivity matches
- [ ] **Always run `flutter clean` and rebuild**

#### Troubleshooting
```bash
# 1. Completely clean build cache
flutter clean
rm -rf android/.gradle
rm -rf android/.idea
rm -rf android/build
rm -rf android/app/build

# 2. Rebuild
flutter pub get
flutter build apk  # or flutter run
```

---

# Part 2: UI Testability

Guidelines for enabling UI automation tests in development/test builds.

## Mock Login Implementation for Testing (MANDATORY)

### Why Is This Needed?
- UI automation tests must be runnable without a real authentication server
- External authentication like OAuth, Apple/Google login does not work in test environments
- Mock login is essential for test stability and speed

### Flutter Implementation

#### 1. Add a Test-Only Login Screen
```dart
// lib/screens/test_login_screen.dart
import 'package:flutter/material.dart';
import 'package:provider/provider.dart';

class TestLoginScreen extends StatelessWidget {
  const TestLoginScreen({super.key});

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      body: Center(
        child: Semantics(
          identifier: 'testLoginScreen',
          child: Column(
            mainAxisAlignment: MainAxisAlignment.center,
            children: [
              const Text('Test Login'),
              const SizedBox(height: 20),
              Semantics(
                identifier: 'mockLoginButton',
                child: ElevatedButton(
                  onPressed: () => _handleMockLogin(context),
                  child: const Text('Mock Login'),
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }

  void _handleMockLogin(BuildContext context) {
    // Set mock user information
    final authProvider = Provider.of<AuthProvider>(context, listen: false);
    authProvider.setMockUser(
      userId: 'test-user-id',
      email: 'test@example.com',
      name: 'Test User',
      token: 'mock-jwt-token-for-testing',
    );

    // Navigate to home screen
    Navigator.of(context).pushReplacementNamed('/home');
  }
}
```

#### 2. Enable Only in Development/Test Builds
```dart
// lib/main.dart
void main() {
  runApp(const MyApp());
}

class MyApp extends StatelessWidget {
  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      routes: {
        '/login': (context) => const LoginScreen(),
        '/home': (context) => const HomeScreen(),

        // Enable only in development/test builds
        if (kDebugMode || const String.fromEnvironment('TEST_MODE') == 'true')
          '/test-login': (context) => const TestLoginScreen(),
      },
    );
  }
}
```

### Precautions
- **Must be excluded from production builds** (check `kDebugMode` or environment variable)
- Mock tokens must not be used for actual API calls

---

# Part 3: UI Overflow Fix

## ⚠️ Important Strategy

### Goal
- Current problem: {overflow_px}px overflow occurring
- Goal: Secure at least {recommended_fix}px of free space

### Fix Strategy

1. **Aggressively reduce padding/margin to 50-70% of current values**
   - Example: Change padding: 12 → 6

2. **Reduce fontSize by 10-20%**
   - Example: Change fontSize: 16 → 14

3. **Reduce spacing values to half or less**
   - Example: Change spacing: 8 → 4

4. **Fix sufficiently at once to completely resolve within 2-3 attempts**

### Prohibited Actions & Principles
❌ Do not make micro-adjustments like 0.5px, 1px, or other small incremental changes — secure ample space and find fundamental solutions instead
✅ Must reduce by at least {overflow_px}px
- Apply the same pattern to all similar components

---

# Part 4: Enum and Localization Handling

## Precautions When Adding Enum Values (CRITICAL!)

### Problem Scenario
When adding new values to an Enum, build failures will occur if all switch statements using that Enum in existing code are not updated.

**Example: Adding 'other' to Gender enum**
```dart
// Before
enum Gender {
  male,   // 0
  female, // 1
}

// After
enum Gender {
  male,   // 0
  female, // 1
  other,  // 2 (newly added)
}
```

### Problems That Occur

#### Problem 1: Unhandled Case in Switch Statement
```dart
// ❌ Build failure: Missing Gender.other case
String getGenderDisplayName(Gender gender) {
  switch (gender) {
    case Gender.male:
      return 'Male';
    case Gender.female:
      return 'Female';
    // Missing Gender.other case!
  }
}
```

**Error Message:**
```
The following _CastError was thrown building ElderlyListScreen:
type 'Null' is not a subtype of type 'String' in type cast
```

#### Problem 2: Missing Bounds Check in Enum Mapping Function
```dart
// ❌ RangeError: value=2 exceeds range
static Gender _parseGender(int value) {
  if (value < 0 || value >= Gender.values.length) {  // When length=2, value=2 fails
    return Gender.male;
  }
  return Gender.values[value];  // RangeError!
}
```

**Error Message:**
```
RangeError (index): Invalid value: Not in inclusive range 0..1: 2
```

### ✅ Correct Solution

#### 1. Search for All Switch Statements Across the Codebase

```bash
# Search for Gender enum usage locations
grep -r "switch.*gender" lib/
grep -r "case Gender\." lib/
```

**Add new case to all switch statements:**
```dart
// ✅ Correct example
String getGenderDisplayName(Gender gender) {
  switch (gender) {
    case Gender.male:
      return l10n.genderMale;
    case Gender.female:
      return l10n.genderFemale;
    case Gender.other:  // New case added!
      return l10n.genderOther;
  }
}
```

#### 2. Add Default Handling to Enum Mapping Functions
```dart
// ✅ Correct example: bounds check + default handling
static Gender _parseGender(int value) {
  if (value < 0 || value >= Gender.values.length) {
    print('Invalid gender value=$value, defaulting to male');
    return Gender.male;
  }
  return Gender.values[value];
}
```

#### 3. Update Test Code As Well
Apply the same switch-statement update pattern (see step 1 above) to all test helper functions in `test/` that switch on the Enum.

### Enum Change Checklist
When adding new values to an Enum, always verify:
- [ ] Add new case to all switch statements (search entire lib/ and test/ directories)
- [ ] Add bounds check and default handling to Enum mapping functions (_parse*, fromInt, etc.)
- [ ] Add related localization keys (l10n) (see next section)
- [ ] Run `flutter analyze` to check for missing cases

---

## AppLocalizations Localization Key Management

### MANDATORY Rules
When adding new localization keys, they **must be added to all language .arb files** simultaneously.

### Problem Scenario
If `l10n.genderOther` is used in code but the `genderOther` key is not defined in the .arb files, a build failure will occur.

**Error Message:**
```
The getter 'genderOther' isn't defined for the class 'AppLocalizations'
```

### ✅ Correct Solution

#### 1. Add to All .arb Files Simultaneously
```bash
# .arb file locations (example)
lib/l10n/
  app_en.arb  # English
  app_ja.arb  # Japanese
  app_ko.arb  # Korean
```

**Add the new key to every .arb file with the language-appropriate translation. Example for English; provide the same keys in `app_ja.arb` (Japanese), `app_ko.arb` (Korean), etc. with translated values:**
```json
// app_en.arb
{
  "genderMale": "Male",
  "genderFemale": "Female",
  "genderOther": "Other"
}
```

#### 2. Run l10n Build
```bash
flutter gen-l10n
```

If the l10n build succeeds, the `AppLocalizations` class is generated in the `.dart_tool/flutter_gen/gen_l10n/` directory.

#### 3. Verify Build
```bash
flutter analyze
flutter build apk --debug
```

### Localization Key Addition Checklist
When adding new localization keys, always verify:
- [ ] Added the same key to **all** .arb files (en, ja, ko, etc.)
- [ ] Provided accurate translations for each language
- [ ] Run `flutter gen-l10n` to regenerate l10n classes
- [ ] Run `flutter analyze` to check for build errors

---

# Part 5: DropdownButtonFormField Safe Handling

## Problem Scenario
The following error can occur with DropdownButtonFormField:

```
'package:flutter/src/material/dropdown.dart':
Failed assertion: line 1561 pos 15:
'items == null || items.isEmpty || value == null ||
 items.where((DropdownMenuItem<T> item) {
   return item.value == value;
 }).length == 1'
```

**Cause:**
1. The selected value exists 0 or 2+ times in the items list
2. During async data loading, value is set but items have not loaded yet

### ❌ Incorrect Example

```dart
DropdownButtonFormField<String>(
  value: _careManager,  // "Hong Gildong"
  items: careManagers.map((cm) => DropdownMenuItem(
    value: cm.name,  // ["Hong Gildong", "Hong Gildong", "Kim Cheolsu"] - duplicates!
    child: Text(cm.name),
  )).toList(),
  onChanged: (value) => setState(() => _careManager = value),
)
```

### ✅ Correct Solution

#### 1. Helper Method: Remove Duplicates and Preserve Current Value
```dart
List<DropdownMenuItem<String>> _buildCareManagerDropdownItems() {
  // 1. Remove duplicates
  final uniqueNames = careManagers.map((cm) => cm.name).toSet().toList();

  // 2. Add current selected value if it's not in the list
  if (_careManager != null &&
      _careManager!.isNotEmpty &&
      !uniqueNames.contains(_careManager)) {
    uniqueNames.insert(0, _careManager!);
  }

  // 3. Create DropdownMenuItems
  return uniqueNames.map((name) => DropdownMenuItem(
    value: name,
    child: Text(name),
  )).toList();
}
```

#### 2. Helper Method: Validate Selected Value
```dart
String? _getSafeDropdownValue() {
  // Check if current value exists in items list
  final items = _buildCareManagerDropdownItems();
  final valueExists = items.any((item) => item.value == _careManager);

  return valueExists ? _careManager : null;
}
```

#### 3. Usage in DropdownButtonFormField
```dart
DropdownButtonFormField<String>(
  value: _getSafeDropdownValue(),  // Pass only validated value
  items: _buildCareManagerDropdownItems(),  // Deduplicated items
  onChanged: (value) => setState(() => _careManager = value),
  decoration: const InputDecoration(
    labelText: 'Care Manager',
  ),
)
```

### DropdownButtonFormField Usage Checklist
When using Dropdown, always verify:
- [ ] Are there no duplicate values in the items list? (use `toSet().toList()`)
- [ ] Does the selected value exist in the items list?
- [ ] Is the initial value safely handled during async loading?
- [ ] Is the duplicate removal and value validation logic separated into helper methods?

---

# Part 6: Android ProGuard/R8 Configuration

## ProGuard Configuration Required for Release Builds

### Problem Scenario
During the R8 minification process in Android Release builds, the following classes may be removed causing runtime errors:

1. **HTTP Client Class Removal**
   - OkHttp, OkIO, SSL/TLS related classes are removed during obfuscation
   - Network communication failure (e.g., "Please check your network connection" error)
   - Works normally in Debug mode but fails only in Release mode

2. **Google Play Core Library Class Missing**
   - Classes referenced by Flutter's deferred components are removed
   - Build failure: `Missing class com.google.android.play.core.splitcompat.SplitCompatApplication`

### ✅ Correct Solution

#### Create and Configure proguard-rules.pro File

**Location:** `android/app/proguard-rules.pro`

```proguard
# OkHttp & OkIO - HTTP client library
-dontwarn okhttp3.**
-dontwarn okio.**
-keep class okhttp3.** { *; }
-keep class okio.** { *; }
-keep interface okhttp3.** { *; }
-keep interface okio.** { *; }

# SSL/TLS - Secure communication
-dontwarn javax.annotation.**
-dontwarn org.conscrypt.**
-keep class javax.net.ssl.** { *; }
-keep class org.conscrypt.** { *; }

# Google Play Core - Flutter deferred components
-dontwarn com.google.android.play.core.**
-keep class com.google.android.play.core.** { *; }
-keep interface com.google.android.play.core.** { *; }
```

#### Enable ProGuard in build.gradle

**Location:** `android/app/build.gradle` (or `build.gradle.kts`)

```gradle
android {
    buildTypes {
        release {
            minifyEnabled true
            shrinkResources true
            proguardFiles getDefaultProguardFile('proguard-android-optimize.txt'), 'proguard-rules.pro'
            signingConfig signingConfigs.release
        }
    }
}
```

#### Add network_security_config.xml

**Location:** `android/app/src/main/res/xml/network_security_config.xml`

```xml
<?xml version="1.0" encoding="utf-8"?>
<network-security-config>
    <base-config cleartextTrafficPermitted="true">
        <trust-anchors>
            <certificates src="system" />
            <certificates src="user" />
        </trust-anchors>
    </base-config>
</network-security-config>
```

#### Apply Network Configuration in AndroidManifest.xml

**Location:** `android/app/src/main/AndroidManifest.xml`

```xml
<manifest ...>
    <!-- Explicitly declare network permissions -->
    <uses-permission android:name="android.permission.INTERNET" />
    <uses-permission android:name="android.permission.ACCESS_NETWORK_STATE" />

    <application
        ...
        android:usesCleartextTraffic="true"
        android:networkSecurityConfig="@xml/network_security_config">
        ...
    </application>
</manifest>
```

### ProGuard Configuration Checklist
Before Release build, always verify:
- [ ] Has `proguard-rules.pro` file been created?
- [ ] Are OkHttp, OkIO, SSL/TLS, and Google Play Core rules included?
- [ ] Is `proguardFiles` configured in `build.gradle`?
- [ ] Has `network_security_config.xml` been created?
- [ ] Are network permissions and configuration applied in `AndroidManifest.xml`?
- [ ] Has Release APK build and actual device testing been completed?

---

## CRITICAL - Verify Package Imports Match pubspec.yaml (Build Failure Prevention)

> 🔴 **Recurring Bug (Ticket #866):** `package:logging/logging.dart` was imported in source code but `logging` was not listed in `pubspec.yaml` dependencies. This caused build failure: `Couldn't resolve the package 'logging'`. The fix was to replace `Logger` usage with `debugPrint` (built into Flutter).

**Before importing any `package:` import, verify the package exists in `pubspec.yaml`:**

```bash
# Check if a package is in dependencies
grep 'logging:' pubspec.yaml
```

**Rules:**
1. **Every `import 'package:X/...'` statement requires `X` in `pubspec.yaml` dependencies**
2. For logging, prefer `debugPrint` (built into Flutter, no extra dependency) over `package:logging`
3. If you add a new `import 'package:X/...'`, also run `flutter pub add X` or manually add to `pubspec.yaml`
4. This error only appears at build time, not in IDE autocomplete — always verify before committing

---

## CRITICAL - Gitignore Rules for Build-Required and Already-Tracked Files

> 🔴 **Recurring Bug (Tickets #1082, #1084, #1085, #1086, #1051, #1053 — cascading build failures; #982, #979 — ignored files still appearing in commits):** Files imported by source code (e.g., `auth_credentials.dart`) or required by the build system (e.g., Firebase config files) were added to `.gitignore`. In fresh clones (CI, isolated workspaces), these files do NOT exist, causing `uri_does_not_exist`, `Couldn't resolve package`, and similar build errors. Separately, adding an **already-committed** file to `.gitignore` does NOT stop tracking it — it keeps appearing in `git status` and future commits.

### 1. Never Gitignore Files Required by the Build

**If a file is imported by source code OR required by the build system, it MUST be committed to git.**

#### Files that MUST NOT be gitignored

- Any Dart file referenced by an `import` statement (e.g., `lib/config/auth_credentials.dart`)
- Firebase config files:
  - `lib/firebase_options.dart` — Required for `Firebase.initializeApp()`
  - `android/app/google-services.json` — Required for Android Firebase SDK
  - `ios/Runner/GoogleService-Info.plist` — Required for iOS Firebase SDK

```bash
# ❌ WRONG: Gitignoring a file that is imported or build-required
echo "lib/config/auth_credentials.dart" >> .gitignore
echo "lib/firebase_options.dart" >> .gitignore            # BUILD WILL FAIL!
echo "android/app/google-services.json" >> android/.gitignore  # BUILD WILL FAIL!
echo "Runner/GoogleService-Info.plist" >> ios/.gitignore  # BUILD WILL FAIL!

# ✅ CORRECT: Keep committed. For secrets, use bcrypt hashing or environment variables.
# Check if accidentally gitignored:
grep -n "firebase_options" .gitignore
grep -n "google-services" android/.gitignore
grep -n "GoogleService-Info" ios/.gitignore
```

### 2. Already-Tracked Files Need `git rm --cached`

**Adding to `.gitignore` alone is NOT enough if the file is already tracked:**

```bash
# ❌ WRONG: Just adding to .gitignore — file is still tracked!
echo "some/tracked/file" >> .gitignore
# File will STILL appear in `git status` and future commits

# ✅ CORRECT: Remove from git index FIRST, then add to .gitignore
git rm --cached some/tracked/file
# Now add to .gitignore
echo "some/tracked/file" >> .gitignore
```

**Rules:**
1. **NEVER add a file to `.gitignore` if any other source file has an `import` statement pointing to it**
2. **NEVER add Firebase config files to `.gitignore`** — they are required for builds
3. Before adding ANY file to `.gitignore`, search for imports (`grep -rn "filename" lib/`) **and** check if it's already tracked (`git ls-files <filepath>`)
4. If already tracked, run `git rm --cached <filepath>` BEFORE or AFTER adding to `.gitignore` — this removes it from the git index only; the file stays on disk
5. If a file contains secrets, refactor to use **environment variables** or **runtime configuration** — or use **bcrypt/argon2** hashing (see Password Hashing section below) so the hashed values are safe to commit
6. If files are missing after a build failure, check all `.gitignore` files (root, `android/`, `ios/`) and restore them

---

## CRITICAL - Password Hashing Must Use bcrypt (Not SHA-256)

> 🔴 **Recurring Bug (Tickets #1087, #1079 — code review failures):** Passwords were hashed with plain SHA-256 (no salt). SHA-256 is too fast for password hashing, making it vulnerable to rainbow table and brute-force attacks. Additionally, comments like `// sha256('sakura123')` exposed plaintext passwords in source code.

**Use bcrypt (or argon2) for all password hashing:**

```dart
// ❌ WRONG: SHA-256 without salt
import 'package:crypto/crypto.dart';
final hash = sha256.convert(utf8.encode(password)).toString();

// ❌ WRONG: Comments exposing plaintext passwords
const passwordHash = 'abc123...'; // sha256('sakura123') ← NEVER DO THIS

// ✅ CORRECT: bcrypt with automatic salt
import 'package:bcrypt/bcrypt.dart';
final hash = BCrypt.hashpw(password, BCrypt.gensalt());
final isValid = BCrypt.checkpw(password, storedHash);
```

**Rules:**
1. **NEVER use SHA-256, MD5, or SHA-1** for password hashing — use `bcrypt` (add `bcrypt: ^1.2.0` to `pubspec.yaml`)
2. **NEVER include plaintext passwords in comments** (e.g., `// sha256('password123')`)
3. When storing credential hashes in source code, bcrypt hashes (starting with `$2a$` or `$2b$`) are safe because they include built-in salt
4. For mobile apps where credentials are stored locally, bcrypt is sufficient — the binary makes extraction difficult

---

## CRITICAL - iOS Podfile Deployment Target Override (MANDATORY)

> 🔴 **Recurring Bug (Tickets #1052, #1054, #1056 — 3 consecutive iOS build failures):** Third-party pods (e.g., `DKImagePickerController`) set `IPHONEOS_DEPLOYMENT_TARGET` to 9.0, but Xcode 15+ requires minimum 12.0. The `post_install` hook must unconditionally override ALL pod targets to the project's minimum version.

**The Podfile `post_install` hook must force-set deployment target for ALL pods:**

```ruby
# ios/Podfile
platform :ios, '13.0'

post_install do |installer|
  installer.pods_project.targets.each do |target|
    flutter_additional_ios_build_settings(target)
    target.build_configurations.each do |config|
      # ✅ UNCONDITIONAL override — force ALL pods to minimum 13.0
      config.build_settings['IPHONEOS_DEPLOYMENT_TARGET'] = '13.0'
    end
  end
end
```

```ruby
# ❌ WRONG: Conditional override — misses pods already at target version
config.build_settings['IPHONEOS_DEPLOYMENT_TARGET'] = '13.0' if config.build_settings['IPHONEOS_DEPLOYMENT_TARGET'].to_f < 13.0
```

**Rules:**
1. **Always use unconditional override** in `post_install` to force `IPHONEOS_DEPLOYMENT_TARGET = '13.0'` for all pod targets — do NOT use `< 13.0` conditional
2. **Add `Podfile.lock` to `ios/.gitignore`** to prevent stale lock files from causing dependency resolution failures

---

## CRITICAL - Xcode Build Phase Configuration (MANDATORY)

> 🔴 **Recurring Bug (Tickets #1059, #1060 — consecutive iOS archive failures):** Xcode build phases with `alwaysOutOfDate = 1` flag or missing input/output file paths cause archive (IPA) builds to fail. The "Run Script" and "Thin Binary" phases must have proper dependency analysis configuration.

**When modifying `ios/Runner.xcodeproj/project.pbxproj`:**

1. **NEVER add `alwaysOutOfDate = 1`** to "Run Script" and "Thin Binary" build phases — it forces scripts to run every build and breaks archive (remove if already present)
2. **Add input/output file paths** to enable "Based on dependency analysis":
   - "Run Script" phase: input = `Generated.xcconfig`, output = flutter build output
   - "Thin Binary" phase: output = thin binary output
3. After modifying `project.pbxproj`, verify with `flutter build ipa` (or at minimum check the file structure is valid)

