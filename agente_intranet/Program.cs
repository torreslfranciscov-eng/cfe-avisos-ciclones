using System.Net;
using System.Net.Http.Headers;
using System.Text.Json;

// Espera solicitudes de Centinela (Render) y sube la imagen local en ese momento.
// CENTINELA_URL    URL pública de Centinela en Render
// AGENT_TOKEN      mismo valor que en Render
// POWER_IMAGE_PATH archivo PNG, o carpeta (se toma el PNG más reciente)

string Setting(string name) =>
    Environment.GetEnvironmentVariable(name) is { Length: > 0 } value
        ? value.Trim()
        : throw new InvalidOperationException($"Falta la variable de entorno {name}");

var server = Setting("CENTINELA_URL").TrimEnd('/');
var images = new Dictionary<string, string> { ["power"] = Setting("POWER_IMAGE_PATH") };

using var http = new HttpClient { Timeout = TimeSpan.FromSeconds(60) };
http.DefaultRequestHeaders.Authorization = new AuthenticationHeaderValue("Bearer", Setting("AGENT_TOKEN"));

Log($"Esperando solicitudes de {server}");
var retrySeconds = 5;
while (true)
{
    try
    {
        using var next = await http.GetAsync($"{server}/api/agent/next");
        if (next.StatusCode != HttpStatusCode.NoContent)
        {
            next.EnsureSuccessStatusCode();
            using var job = JsonDocument.Parse(await next.Content.ReadAsStringAsync());
            await SendImageAsync(job.RootElement.GetProperty("id").GetString()!,
                                 job.RootElement.GetProperty("image").GetString()!);
        }
        retrySeconds = 5;
    }
    catch (Exception ex)
    {
        Log($"ERROR: {ex.Message} Reintento en {retrySeconds} s.");
        await Task.Delay(TimeSpan.FromSeconds(retrySeconds));
        retrySeconds = Math.Min(retrySeconds * 2, 60);
    }
}

async Task SendImageAsync(string id, string key)
{
    if (!images.TryGetValue(key, out var path))
        throw new InvalidOperationException($"Imagen no configurada: {key}.");

    var (data, modified) = await ReadPngAsync(path);
    using var content = new ByteArrayContent(data);
    content.Headers.ContentType = new MediaTypeHeaderValue("image/png");
    using var request = new HttpRequestMessage(HttpMethod.Post, $"{server}/api/agent/upload/{id}") { Content = content };
    request.Headers.Add("X-Image-Modified", modified.ToUnixTimeSeconds().ToString());
    using var response = await http.SendAsync(request);
    response.EnsureSuccessStatusCode();
    Log($"Enviada '{key}' ({data.Length / 1024} KB, modificada {modified.ToLocalTime():HH:mm:ss})");
}

// Otro proceso reescribe el archivo: si está a medias, se reintenta.
static async Task<(byte[] Data, DateTimeOffset Modified)> ReadPngAsync(string path)
{
    for (var attempt = 1; ; attempt++)
    {
        try
        {
            var file = Directory.Exists(path)
                ? new DirectoryInfo(path).GetFiles("*.png").MaxBy(f => f.LastWriteTimeUtc)
                    ?? throw new FileNotFoundException($"No hay PNG en {path}.")
                : new FileInfo(path);
            using var stream = new FileStream(file.FullName, FileMode.Open, FileAccess.Read,
                                              FileShare.ReadWrite | FileShare.Delete);
            using var buffer = new MemoryStream();
            await stream.CopyToAsync(buffer);
            var data = buffer.ToArray();
            // Todo PNG completo termina con el bloque IEND.
            if (data.Length < 20 || !data.AsSpan()[^8..^4].SequenceEqual("IEND"u8))
                throw new IOException($"PNG incompleto: {file.Name}.");
            return (data, new DateTimeOffset(file.LastWriteTimeUtc));
        }
        catch (IOException) when (attempt < 5)
        {
            await Task.Delay(300);
        }
    }
}

static void Log(string message) => Console.WriteLine($"{DateTime.Now:yyyy-MM-dd HH:mm:ss} {message}");
