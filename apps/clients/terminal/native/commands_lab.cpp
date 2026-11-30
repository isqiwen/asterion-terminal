#include "application_impl.hpp"
#include <fstream>

namespace asterion::terminal {
namespace {

std::string prepared_python_version(const std::filesystem::path& interpreter)
{
    try {
        const auto manifest = interpreter.parent_path().parent_path() / "manifest.json";
        std::ifstream input(manifest, std::ios::binary);
        if (!input)
            return {};
        const std::string text{std::istreambuf_iterator<char>(input), {}};
        return parse_json(text, 64 * 1024).value("python", std::string{});
    } catch (...) {
        return {};
    }
}

} // namespace

void Application::Impl::register_lab_commands()
{
    // The first launch installs the Python runtime; the page polls its progress.
    // A development or test entry names its prepared interpreter: that runtime is ready.
    const auto runtime = [this] {
        return environment_path("ASTERION_PYTHON")
            ? json{{"state", "ready"}, {"error", ""}, {"modules", json::array()}}
            : python_runtime.status();
    };
    const auto lab_info = [this](std::uint64_t cache_bytes) {
        const auto prepared = environment_path("ASTERION_PYTHON");
        const auto interpreter = python();
        return json{
            {"cache_directory", LabSupervisor::cache_directory().string()},
            {"cache_bytes", cache_bytes},
            {"python_state",
                prepared ? std::string{"ready"}
                         : python_runtime.status().at("state").get<std::string>()},
            {"python_version",
                prepared ? prepared_python_version(*prepared) : python_runtime.version()},
            {"python_executable", interpreter ? interpreter->string() : std::string{}},
            {"asterion_root", asterion_root().string()}
        };
    };
    command("runtime.python.status", [this, runtime](const json& p) -> PolledTask<Response> {
        fields(p, {});
        auto result = snapshot();
        result.values["python_runtime"] = runtime();
        co_return result;
    });
    command("runtime.python.install", [this, runtime](const json& p) -> PolledTask<Response> {
        fields(p, {});
        if (!environment_path("ASTERION_PYTHON"))
            python_runtime.install();
        auto result = snapshot();
        result.values["python_runtime"] = runtime();
        co_return result;
    });
    // Where the Electron main process (or the development server) sends the
    // UI's lab requests. It resolves this itself rather than trust a path from
    // the page.
    command("lab.endpoint", [this](const json& p) -> PolledTask<Response> {
        fields(p, {});
        const auto address = co_await PollFuture{lab.serving()};
        auto result = snapshot();
        result.values["lab_endpoint"] = {
            {"endpoint", address.endpoint},
            {"service", address.session}
        };
        co_return result;
    });
    command("lab.info", [this, lab_info](const json& p) -> PolledTask<Response> {
        fields(p, {});
        const auto bytes = co_await service_io.read<std::uint64_t>([] {
            return LabSupervisor::cache_bytes();
        });
        auto result = snapshot();
        result.values["lab_info"] = lab_info(bytes);
        co_return result;
    });
    command("lab.restart", [this](const json& p) -> PolledTask<Response> {
        fields(p, {});
        co_await PollFuture{lab.restart()};
        co_return snapshot();
    });
    command("lab.cache.clear", [this, lab_info](const json& p) -> PolledTask<Response> {
        fields(p, {});
        const auto remaining = co_await PollFuture{lab.clear_cache()};
        auto result = snapshot();
        result.values["lab_info"] = lab_info(remaining);
        co_return result;
    });
}

} // namespace asterion::terminal
