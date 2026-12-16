using System.Text.Json.Nodes;

namespace SmsWorkbench.Tests;

/// <summary>
/// The desktop forwards its registration route as <c>--proxy</c>/<c>--proxy-pool</c>,
/// and a non-empty <c>--proxy-pool</c> suppresses the backend's lane resolution
/// (<c>cli_dispatch.proxy_pool_values</c>). So this resolver must read the same
/// lane the backend owns, or a lane-only edit never reaches a UI-launched batch.
/// </summary>
public sealed class WorkbenchSettingsResolverTests
{
    [Fact]
    public void The_protocol_lane_wins_over_the_legacy_registration_and_pool_keys()
    {
        using var directory = new TempDirectory();
        WriteMerged(directory.Path, new JsonObject
        {
            ["proxy"] = new JsonObject
            {
                ["registration"] = "socks5://old-registration@old.example:2000",
                ["pool"] = new JsonArray("socks5://old-pool@old.example:2000"),
                ["lanes"] = new JsonObject
                {
                    ["protocol_registration"] = new JsonObject
                    {
                        ["pool"] = new JsonArray("http://lane-1@new.example:7777", "http://lane-2@new.example:7777"),
                    },
                },
            },
        });

        Assert.Equal(
            new[] { "http://lane-1@new.example:7777", "http://lane-2@new.example:7777" },
            WorkbenchSettingsResolver.GetRegistrationProxyPool(Settings(directory.Path)));
        Assert.Equal("http://lane-1@new.example:7777", WorkbenchSettingsResolver.GetRegistrationProxy(Settings(directory.Path)));
    }

    [Fact]
    public void A_browser_driver_reads_the_browser_lane()
    {
        using var directory = new TempDirectory();
        WriteMerged(directory.Path, new JsonObject
        {
            ["registration"] = new JsonObject { ["driver"] = "browser" },
            ["proxy"] = new JsonObject
            {
                ["lanes"] = new JsonObject
                {
                    ["protocol_registration"] = new JsonArray("http://protocol@new.example:7777"),
                    ["browser_registration"] = new JsonObject
                    {
                        ["pool"] = new JsonArray("http://browser@new.example:7777"),
                    },
                },
            },
        });

        Assert.Equal(
            new[] { "http://browser@new.example:7777" },
            WorkbenchSettingsResolver.GetRegistrationProxyPool(Settings(directory.Path)));
    }

    [Fact]
    public void A_lane_declared_as_a_bare_object_never_leaks_json_text_as_a_proxy()
    {
        using var directory = new TempDirectory();
        WriteMerged(directory.Path, new JsonObject
        {
            ["proxy"] = new JsonObject
            {
                ["registration"] = "socks5://legacy@old.example:2000",
                ["lanes"] = new JsonObject
                {
                    ["protocol_registration"] = new JsonObject { ["unknown_key"] = "x" },
                },
            },
        });

        Assert.Equal(
            new[] { "socks5://legacy@old.example:2000" },
            WorkbenchSettingsResolver.GetRegistrationProxyPool(Settings(directory.Path)));
    }

    [Fact]
    public void Without_a_lane_the_legacy_registration_plus_pool_pair_is_forwarded()
    {
        using var directory = new TempDirectory();
        WriteMerged(directory.Path, new JsonObject
        {
            ["proxy"] = new JsonObject
            {
                ["registration"] = "socks5://a@old.example:2000",
                ["pool"] = new JsonArray("socks5://a@old.example:2000", "socks5://b@old.example:2000"),
            },
        });

        Assert.Equal(
            new[] { "socks5://a@old.example:2000", "socks5://b@old.example:2000" },
            WorkbenchSettingsResolver.GetRegistrationProxyPool(Settings(directory.Path)));
    }

    private static SettingsService Settings(string root) => new(new TestApplicationPaths(root));

    /// <summary>Write a merged config object through the shard splitter the app uses.</summary>
    private static void WriteMerged(string root, JsonObject merged)
        => ConfigStore.WriteShards(new TestApplicationPaths(root), merged);

    private sealed class TempDirectory : IDisposable
    {
        public TempDirectory()
        {
            Path = System.IO.Path.Combine(System.IO.Path.GetTempPath(), "grt-resolver-" + Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(Path);
        }

        public string Path { get; }

        public void Dispose()
        {
            try
            {
                Directory.Delete(Path, recursive: true);
            }
            catch (IOException)
            {
                // A locked temp directory is not this test's failure to report.
            }
        }
    }
}
