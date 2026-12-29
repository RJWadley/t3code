const { withAppBuildGradle } = require("expo/config-plugins");

// The personal APK and every subsequent update need the same key. Never fall back to Expo's debug key.
// The one exception is T3_PERSONAL_UNSIGNED=1 (the CI build, which never holds the key): it keeps
// the template's temporary debug signature, and the caller must re-sign the APK offline with
// `apksigner sign` before it is installed or published.
module.exports = (config) =>
  withAppBuildGradle(config, (mod) => {
    if (process.env.T3_PERSONAL_UNSIGNED === "1") return mod;
    const gradle = mod.modResults.contents;
    const signing = /^( +)signingConfigs \{/m;
    const release =
      /(buildTypes\s*\{[^]*?\brelease\s*\{[^}]*?)signingConfig signingConfigs\.debug\b/;
    if (!signing.test(gradle) || !release.test(gradle)) {
      throw new Error("Check personal release signing against the generated Android template.");
    }
    mod.modResults.contents = gradle
      .replace(
        signing,
        `$&
        personal {
            def propertiesFile = System.getenv("T3_PERSONAL_SIGNING")
            if (!propertiesFile) throw new GradleException("Set T3_PERSONAL_SIGNING to the private signing properties file")
            def credentials = new Properties()
            file(propertiesFile).withInputStream { credentials.load(it) }
            storeFile file(credentials.getProperty("storeFile"))
            storePassword credentials.getProperty("storePassword")
            keyAlias credentials.getProperty("keyAlias")
            keyPassword credentials.getProperty("keyPassword")
        }`,
      )
      .replace(release, "$1signingConfig signingConfigs.personal");
    return mod;
  });
