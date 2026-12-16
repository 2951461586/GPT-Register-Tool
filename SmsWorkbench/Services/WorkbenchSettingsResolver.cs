namespace SmsWorkbench.Services
{
    /// <summary>
    /// Window-independent resolver for workbench settings, proxy routes, data paths,
    /// URL validation, and lightweight display formatting extracted from MainWindow.Helpers.
    /// </summary>
    public static class WorkbenchSettingsResolver
    {
        public static string GetRegistrationProxy(ISettingsService settings)
        {
            List<string> lane = ReadLanePool(settings, RegistrationProxyLane(settings));
            if (lane.Count > 0)
            {
                return lane[0];
            }
            return BackendJson.FirstNonEmpty(
                settings.GetString("proxy.registration"),
                settings.GetString("registration_proxy"),
                settings.GetString("proxy.default"));
        }

        /// <summary>
        /// The registration route the desktop forwards as <c>--proxy</c>/<c>--proxy-pool</c>.
        /// </summary>
        /// <remarks>
        /// <c>proxy.lanes.&lt;lane&gt;</c> is the backend's canonical owner
        /// (<c>proxy_pool_for</c>), so it is read first: forwarding only the legacy
        /// <c>proxy.registration</c> + <c>proxy.pool</c> pair made a lane-only edit
        /// invisible to every UI-launched batch, because a non-empty
        /// <c>--proxy-pool</c> suppresses lane resolution on the backend
        /// (<c>cli_dispatch.proxy_pool_values</c>).
        /// </remarks>
        public static List<string> GetRegistrationProxyPool(ISettingsService settings)
        {
            List<string> lane = ReadLanePool(settings, RegistrationProxyLane(settings));
            if (lane.Count > 0)
            {
                return lane;
            }

            var values = new List<string>();
            string primary = GetRegistrationProxy(settings);
            if (primary.Length > 0)
            {
                values.Add(primary);
            }
            values.AddRange(settings.GetStringList("proxy.pool"));
            return values
                .Select(item => item.Trim())
                .Where(item => item.Length > 0)
                .Distinct(StringComparer.OrdinalIgnoreCase)
                .ToList();
        }

        /// <summary>Lane name for the configured registration driver, matching
        /// <c>cli_dispatch.registration_proxy_lane</c>: protocol is the default.</summary>
        private static string RegistrationProxyLane(ISettingsService settings)
        {
            string driver = settings.GetString("registration.driver").Trim().ToLowerInvariant();
            return driver.Length == 0 || driver == "protocol"
                ? "protocol_registration"
                : "browser_registration";
        }

        /// <summary>Read <c>proxy.lanes.&lt;lane&gt;</c> in every shape the Python reader
        /// accepts: a bare list, a single string, or an object with
        /// <c>pool</c>/<c>proxies</c>/<c>default</c>.</summary>
        private static List<string> ReadLanePool(ISettingsService settings, string lane)
        {
            foreach (string path in new[]
                     {
                         $"proxy.lanes.{lane}.pool",
                         $"proxy.lanes.{lane}.proxies",
                         $"proxy.lanes.{lane}.default",
                         $"proxy.lanes.{lane}",
                     })
            {
                var values = new List<string>();
                foreach (string item in settings.GetStringList(path))
                {
                    string raw = (item ?? "").Trim();
                    // GetStringList stringifies a JsonObject, so an object-shaped lane
                    // without a pool key reads back as JSON text -- never a proxy.
                    if (raw.Length == 0 || raw.StartsWith('{')) continue;
                    values.Add(raw);
                }
                if (values.Count > 0)
                {
                    return values.Distinct(StringComparer.OrdinalIgnoreCase).ToList();
                }
            }
            return new List<string>();
        }

        public static string GetMailboxProxy(ISettingsService settings)
        {
            return BackendJson.FirstNonEmpty(
                settings.GetString("mailbox_proxy"),
                settings.GetString("email_registration.mailbox_proxy"),
                settings.GetString("proxy.mailbox"));
        }

        public static string GetConfiguredCfWorkerDomain(ISettingsService settings)
        {
            string domain = settings.GetString("email_registration.cfworker_domain").Trim().TrimStart('@');
            if (domain.Length > 0)
            {
                return domain;
            }
            domain = settings.GetString("email_registration.cfworker.domain").Trim().TrimStart('@');
            return domain.Length > 0 ? domain : "liziai.cloud";
        }

        public static string GetConfiguredSmailrDomain(ISettingsService settings)
        {
            string domain = settings.GetString("email_registration.smailr.default_domain").Trim().TrimStart('@');
            if (domain.Length > 0)
            {
                return domain;
            }
            domain = settings.GetString("email_registration.smailr.domain").Trim().TrimStart('@');
            return domain.Length > 0 ? domain : "smailr.com";
        }

        public static string GetDatabasePath(string rootDir, ISettingsService settings)
        {
            string configured = settings.GetString("storage.sqlite_path");
            if (configured.Length == 0)
            {
                return Path.Combine(rootDir, "runtime", "accounts.sqlite3");
            }
            string expanded = Environment.ExpandEnvironmentVariables(configured);
            return Path.IsPathRooted(expanded) ? expanded : Path.Combine(rootDir, expanded);
        }

        public static string GetMailboxTokenFile(string rootDir, string configDir, ISettingsService settings)
        {
            string configured = settings.GetString("email_registration.token_file");
            string expanded = configured.Length > 0 ? Environment.ExpandEnvironmentVariables(configured) : "mailbox_tokens.txt";
            if (Path.IsPathRooted(expanded))
            {
                return expanded;
            }
            string inConfigDir = Path.Combine(configDir, expanded);
            string legacy = Path.Combine(rootDir, expanded);
            return !File.Exists(inConfigDir) && File.Exists(legacy) ? legacy : inConfigDir;
        }

        public static bool ShouldOpenWithNotepad(string? path)
        {
            string extension = Path.GetExtension(path ?? string.Empty).ToLowerInvariant();
            return extension == ".json" || extension == ".txt" || extension == ".log";
        }

        public static bool IsHttpUrl(string? url)
        {
            return Uri.TryCreate(url, UriKind.Absolute, out Uri? uri)
                && (uri.Scheme == Uri.UriSchemeHttp || uri.Scheme == Uri.UriSchemeHttps);
        }

        public static string OnlyDigits(string? raw)
        {
            string digits = new string((raw ?? string.Empty).Where(char.IsDigit).ToArray());
            return digits.Length == 0 ? "0" : digits;
        }

        public static string Mask(string? value)
        {
            string trimmed = (value ?? string.Empty).Trim();
            return trimmed.Length <= 12
                ? trimmed
                : trimmed.Substring(0, 6) + "..." + trimmed.Substring(trimmed.Length - 4);
        }
    }
}
