$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$previewDirectory = Join-Path $root 'data/ui'
New-Item -ItemType Directory -Path $previewDirectory -Force | Out-Null
$images = @()
foreach ($size in @(16, 32, 48, 256)) {
    $bitmap = New-Object System.Drawing.Bitmap($size, $size)
    $graphics = [System.Drawing.Graphics]::FromImage($bitmap)
    $graphics.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
    $graphics.ScaleTransform($size / 256.0, $size / 256.0)
    $blue = New-Object System.Drawing.SolidBrush([System.Drawing.ColorTranslator]::FromHtml('#1654b8'))
    $green = New-Object System.Drawing.SolidBrush([System.Drawing.ColorTranslator]::FromHtml('#73e2b1'))
    $pen = New-Object System.Drawing.Pen([System.Drawing.Color]::White, 16)
    $pen.StartCap = $pen.EndCap = [System.Drawing.Drawing2D.LineCap]::Round
    $graphics.FillEllipse($blue, 8, 8, 240, 240)
    $graphics.DrawLine($pen, 128, 62, 128, 116)
    $graphics.DrawLine($pen, 64, 116, 192, 116)
    $graphics.DrawLine($pen, 64, 116, 64, 174)
    $graphics.DrawLine($pen, 192, 116, 192, 174)
    $graphics.FillEllipse($green, 105, 37, 46, 46)
    $graphics.FillEllipse([System.Drawing.Brushes]::White, 41, 159, 46, 46)
    $graphics.FillEllipse([System.Drawing.Brushes]::White, 169, 159, 46, 46)
    $stream = New-Object System.IO.MemoryStream
    $bitmap.Save($stream, [System.Drawing.Imaging.ImageFormat]::Png)
    $images += ,@{Size = $size; Bytes = $stream.ToArray()}
    if ($size -eq 256) { $bitmap.Save((Join-Path $previewDirectory 'branch-icon-preview.png')) }
    $stream.Dispose(); $pen.Dispose(); $blue.Dispose(); $green.Dispose(); $graphics.Dispose(); $bitmap.Dispose()
}
$output = [System.IO.File]::Create((Join-Path $root 'trends/panel/static/branch_icon.ico'))
$writer = New-Object System.IO.BinaryWriter($output)
try {
    $writer.Write([uint16]0); $writer.Write([uint16]1); $writer.Write([uint16]$images.Count)
    $offset = 6 + 16 * $images.Count
    foreach ($image in $images) {
        $dimension = if ($image.Size -eq 256) { 0 } else { $image.Size }
        $writer.Write([byte]$dimension); $writer.Write([byte]$dimension)
        $writer.Write([byte]0); $writer.Write([byte]0)
        $writer.Write([uint16]1); $writer.Write([uint16]32)
        $writer.Write([uint32]$image.Bytes.Length); $writer.Write([uint32]$offset)
        $offset += $image.Bytes.Length
    }
    foreach ($image in $images) { $writer.Write([byte[]]$image.Bytes) }
} finally { $writer.Dispose() }
