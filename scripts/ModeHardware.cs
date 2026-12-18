// Standalone desktop monitor. Sampling and NVML lifetime stay on one worker.
using System;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using Microsoft.Win32;

namespace ModeConsole
{
    public sealed class HardwareSample
    {
        public readonly DateTime UtcTime;
        public readonly string CpuName, GpuName;
        public readonly int CoreCount, ThreadCount;
        public readonly double? CpuPercent, GpuPercent, TemperatureC, PowerWatts;
        public readonly double? VramUsedMiB, VramTotalMiB, VramFreeMiB, RamUsedMiB, RamTotalMiB;

        internal HardwareSample(string cpu, int cores, double? cpuLoad, bool hasNvml)
        {
            const double MiB = 1024.0 * 1024;
            CpuName = cpu;
            CoreCount = cores;
            ThreadCount = Environment.ProcessorCount;
            CpuPercent = cpuLoad;
            var ram = new Native.MemoryStatus();
            ram.Size = (uint)Marshal.SizeOf(ram);
            if (Native.GlobalMemoryStatusEx(ref ram) && ram.Total > 0 && ram.Available <= ram.Total)
            {
                RamTotalMiB = ram.Total / MiB;
                RamUsedMiB = (ram.Total - ram.Available) / MiB;
            }

            UtcTime = DateTime.UtcNow;
            IntPtr gpu;
            if (!hasNvml || Native.nvmlDeviceGetHandleByIndex_v2(0, out gpu) != 0) return;
            var name = new StringBuilder(128);
            if (Native.nvmlDeviceGetName(gpu, name, (uint)name.Capacity) == 0)
                GpuName = name.ToString().Trim();
            Native.Utilization usage;
            if (Native.nvmlDeviceGetUtilizationRates(gpu, out usage) == 0 && usage.Gpu <= 100)
                GpuPercent = usage.Gpu;
            uint reading;
            if (Native.nvmlDeviceGetTemperature(gpu, 0, out reading) == 0)
                TemperatureC = reading;
            if (Native.nvmlDeviceGetPowerUsage(gpu, out reading) == 0)
                PowerWatts = reading / 1000.0;

            // As in nvidia-smi, driver-reserved VRAM is neither used nor free.
            var vram = new Native.GpuMemory();
            vram.Version = (2u << 24) | (uint)Marshal.SizeOf(vram);
            if (Native.nvmlDeviceGetMemoryInfo_v2(gpu, ref vram) == 0 && vram.Total > 0 &&
                vram.Used <= vram.Total && vram.Free <= vram.Total)
            {
                VramTotalMiB = vram.Total / MiB;
                VramUsedMiB = vram.Used / MiB;
                VramFreeMiB = vram.Free / MiB;
            }
        }
    }

    public sealed class HardwareMonitor : IDisposable
    {
        private readonly object gate = new object();
        private bool started, stopped;
        private volatile HardwareSample latest;
        private long lastTotal, lastIdle;

        public HardwareSample Latest { get { return latest; } }

        public void Start()
        {
            lock (gate)
            {
                if (started || stopped) return;
                started = true;
                new Thread(Run) { IsBackground = true, Name = "HardwareMonitor" }.Start();
            }
        }

        public void Dispose()
        {
            lock (gate)
            {
                stopped = true;
                Monitor.Pulse(gate);
            }
        }

        private bool Wait(int milliseconds)
        {
            lock (gate)
            {
                if (!stopped) Monitor.Wait(gate, milliseconds);
                return !stopped;
            }
        }

        private double? CpuLoad()
        {
            long idle, kernel, user;
            if (!Native.GetSystemTimes(out idle, out kernel, out user)) return null;
            // Windows includes idle time in the kernel counter.
            long total = kernel + user, elapsed = total - lastTotal, unused = idle - lastIdle;
            bool valid = lastTotal > 0 && elapsed > 0 && unused >= 0 && unused <= elapsed;
            lastTotal = total;
            lastIdle = idle;
            if (!valid) return null;
            return 100.0 * (elapsed - unused) / elapsed;
        }

        private void Run()
        {
            bool nvml = false;
            try
            {
                CpuLoad();
                string cpu = null;
                int cores = 0;
                try
                {
                    cpu = ((string)Registry.GetValue(
                        @"HKEY_LOCAL_MACHINE\HARDWARE\DESCRIPTION\System\CentralProcessor\0",
                        "ProcessorNameString", "")).Trim();
                    cores = Native.CountCores();
                }
                catch (Exception) { /* CPU identity is optional. */ }
                try { nvml = Native.nvmlInit_v2() == 0; }
                catch (Exception) { /* Keep CPU and RAM live without the NVIDIA driver. */ }

                bool readGpu = nvml;
                if (!Wait(250)) return;
                do
                {
                    double? load = CpuLoad();
                    HardwareSample sample;
                    try { sample = new HardwareSample(cpu, cores, load, readGpu); }
                    catch (Exception)
                    {
                        // Older or incomplete NVML installations can lack individual exports.
                        readGpu = false;
                        sample = new HardwareSample(cpu, cores, load, false);
                    }
                    lock (gate)
                    {
                        if (stopped) return;
                        latest = sample;
                    }
                } while (Wait(2000));
            }
            catch (Exception) { latest = null; } // A sensor fault must never close the console.
            finally
            {
                if (nvml)
                {
                    try { Native.nvmlShutdown(); }
                    catch (Exception) { }
                }
            }
        }
    }

    internal static class Native
    {
        [StructLayout(LayoutKind.Sequential)]
        internal struct MemoryStatus
        {
            internal uint Size, Load;
            internal ulong Total, Available, PageTotal, PageFree, VirtualTotal, VirtualFree, ExtendedFree;
        }
        [StructLayout(LayoutKind.Sequential)]
        internal struct GpuMemory
        {
            internal uint Version;
            internal ulong Total, Reserved, Free, Used;
        }
        [StructLayout(LayoutKind.Sequential)]
        internal struct Utilization { internal uint Gpu, Memory; }

        [DllImport("kernel32.dll")]
        internal static extern bool GetSystemTimes(out long idle, out long kernel, out long user);
        [DllImport("kernel32.dll")]
        internal static extern bool GlobalMemoryStatusEx(ref MemoryStatus status);
        [DllImport("kernel32.dll")]
        private static extern bool GetLogicalProcessorInformationEx(int relation, [Out] byte[] buffer, ref uint size);

        internal static int CountCores()
        {
            // RelationProcessorCore returns one variable-length record per physical core.
            uint size = 0;
            GetLogicalProcessorInformationEx(0, null, ref size);
            if (size == 0) return 0;
            byte[] records = new byte[size];
            if (!GetLogicalProcessorInformationEx(0, records, ref size)) return 0;
            int count = 0;
            for (int i = 0; i + 8 <= size; count++)
            {
                int length = BitConverter.ToInt32(records, i + 4);
                if (length < 8 || length > size - i) return 0;
                i += length;
            }
            return count;
        }

        // The desktop shortcut's working directory is not a DLL search path.
        [DefaultDllImportSearchPaths(DllImportSearchPath.System32)]
        [DllImport("nvml.dll", CallingConvention = CallingConvention.Cdecl)]
        internal static extern int nvmlInit_v2();
        [DefaultDllImportSearchPaths(DllImportSearchPath.System32)]
        [DllImport("nvml.dll", CallingConvention = CallingConvention.Cdecl)]
        internal static extern int nvmlShutdown();
        [DefaultDllImportSearchPaths(DllImportSearchPath.System32)]
        [DllImport("nvml.dll", CallingConvention = CallingConvention.Cdecl)]
        internal static extern int nvmlDeviceGetHandleByIndex_v2(uint index, out IntPtr gpu);
        [DefaultDllImportSearchPaths(DllImportSearchPath.System32)]
        [DllImport("nvml.dll", CallingConvention = CallingConvention.Cdecl)]
        internal static extern int nvmlDeviceGetName(IntPtr gpu, StringBuilder name, uint length);
        [DefaultDllImportSearchPaths(DllImportSearchPath.System32)]
        [DllImport("nvml.dll", CallingConvention = CallingConvention.Cdecl)]
        internal static extern int nvmlDeviceGetUtilizationRates(IntPtr gpu, out Utilization utilization);
        [DefaultDllImportSearchPaths(DllImportSearchPath.System32)]
        [DllImport("nvml.dll", CallingConvention = CallingConvention.Cdecl)]
        internal static extern int nvmlDeviceGetMemoryInfo_v2(IntPtr gpu, ref GpuMemory memory);
        [DefaultDllImportSearchPaths(DllImportSearchPath.System32)]
        [DllImport("nvml.dll", CallingConvention = CallingConvention.Cdecl)]
        internal static extern int nvmlDeviceGetTemperature(IntPtr gpu, uint sensor, out uint celsius);
        [DefaultDllImportSearchPaths(DllImportSearchPath.System32)]
        [DllImport("nvml.dll", CallingConvention = CallingConvention.Cdecl)]
        internal static extern int nvmlDeviceGetPowerUsage(IntPtr gpu, out uint milliwatts);
    }
}
