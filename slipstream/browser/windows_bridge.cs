using System;
using System.Diagnostics;
using System.IO;
using System.Threading.Tasks;

internal static class Bridge
{
    private static void Pump(Stream source, Stream target)
    {
        var buffer = new byte[8192];
        int size;
        while ((size = source.Read(buffer, 0, buffer.Length)) > 0)
        {
            target.Write(buffer, 0, size);
            target.Flush();
        }
    }

    private static int Main()
    {
        var command = new ProcessStartInfo(__PYTHON__, __ARGUMENTS__) {
            UseShellExecute = false, CreateNoWindow = true,
            RedirectStandardInput = true, RedirectStandardOutput = true
        };
        using (var process = Process.Start(command))
        {
            Task.Run(() => {
                try { using (var input = process.StandardInput) Pump(Console.OpenStandardInput(), input.BaseStream); }
                catch (IOException) { }
            });
            Pump(process.StandardOutput.BaseStream, Console.OpenStandardOutput());
            process.WaitForExit();
            return process.ExitCode;
        }
    }
}
