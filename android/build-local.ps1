param(
  [Parameter(Mandatory=$true)][string]$Jdk,
  [Parameter(Mandatory=$true)][string]$Tools,
  [Parameter(Mandatory=$true)][string]$Platform
)
$ErrorActionPreference = 'Stop'
function Invoke-Checked([string]$exe, [string[]]$argv) {
  & $exe @argv
  if ($LASTEXITCODE -ne 0) { throw "$exe failed ($LASTEXITCODE)" }
}
$java = "$Jdk/bin/java.exe"
$javac = "$Jdk/bin/javac.exe"
$jar = "$Platform/android.jar"
$work = Join-Path $env:LOCALAPPDATA 'RavunaAndroidBuild'
$null = New-Item -ItemType Directory -Force -Path $work
$bin = (New-Item -ItemType Directory -Path (Join-Path $work ([guid]::NewGuid().ToString('N')))).FullName
$src = "$bin/src"
Copy-Item -Recurse -LiteralPath (Join-Path $PSScriptRoot 'app/src/main') -Destination $src
$out = Join-Path $PSScriptRoot 'build'
$null = New-Item -ItemType Directory -Force -Path $out,"$bin/classes","$bin/checks","$bin/gen"
$manifest = (Get-Content "$src/AndroidManifest.xml" -Raw).Replace('<manifest ', '<manifest package="ru.ravuna.studio" ')
[IO.File]::WriteAllText("$bin/AndroidManifest.xml",$manifest)
Invoke-Checked "$Tools/aapt2.exe" @('compile','--dir',"$src/res",'-o',"$bin/res.zip")
Invoke-Checked "$Tools/aapt2.exe" @('link','-o',"$bin/base.apk",'-I',$jar,'--manifest',"$bin/AndroidManifest.xml",'--java',"$bin/gen",'--min-sdk-version','29','--target-sdk-version','35','--version-code','3','--version-name','0.2.0',"$bin/res.zip")
$files = @(Get-ChildItem "$src/java","$bin/gen" -Filter '*.java' -Recurse | ForEach-Object FullName)
Invoke-Checked $javac (@('-encoding','UTF-8','-source','17','-target','17','-classpath',$jar,'-d',"$bin/classes")+$files)
Invoke-Checked $javac @('-encoding','UTF-8','-classpath',"$bin/classes",'-d',"$bin/checks","$PSScriptRoot/checks/EditsTest.java")
Invoke-Checked $java @('-classpath',"$bin/classes;$bin/checks",'ru.ravuna.studio.EditsTest')
Invoke-Checked "$Jdk/bin/jar.exe" @('cf',"$bin/in.jar",'-C',"$bin/classes",'.')
Invoke-Checked $java @('-cp',"$Tools/lib/d8.jar",'com.android.tools.r8.D8','--min-api','29','--lib',$jar,'--output',$bin,"$bin/in.jar")
Invoke-Checked "$Jdk/bin/jar.exe" @('uf',"$bin/base.apk",'-C',$bin,'classes.dex')
Invoke-Checked "$Tools/zipalign.exe" @('-p','4',"$bin/base.apk","$bin/aligned.apk")
# Android's standard development identity, never use as a publishing key.
$store = "$work/debug.keystore"
if (!(Test-Path -LiteralPath $store)) {
  Invoke-Checked "$Jdk/bin/keytool.exe" @('-genkeypair','-keystore',$store,'-storepass','android','-keypass','android','-alias','androiddebugkey','-dname','CN=Android Debug,O=Android,C=US','-keyalg','RSA','-keysize','2048','-validity','10000')
}
$signer = "$Tools/lib/apksigner.jar"
Invoke-Checked $java @('-jar',$signer,'sign','--ks',$store,'--ks-pass','pass:android','--v4-signing-enabled','false','--out',"$bin/Ravuna.apk","$bin/aligned.apk")
Invoke-Checked $java @('-jar',$signer,'verify','--verbose',"$bin/Ravuna.apk")
Invoke-Checked "$Tools/zipalign.exe" @('-c','4',"$bin/Ravuna.apk")
Invoke-Checked "$Tools/aapt2.exe" @('dump','permissions',"$bin/Ravuna.apk")
Copy-Item -LiteralPath "$bin/Ravuna.apk" -Destination "$out/Ravuna.apk"
Get-FileHash "$out/Ravuna.apk"
