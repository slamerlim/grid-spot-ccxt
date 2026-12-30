#include "sweep_selection_features.hpp"

#include <charconv>
#include <filesystem>
#include <fstream>
#include <iostream>

int main(int argc, char** argv) {
    try {
        const bool wicks = argc == 5 && std::string_view(argv[4]) == "--wicks";
        const bool windows = argc == 5 && std::string_view(argv[4]) == "--windows";
        if (argc != 4 && !wicks && !windows) throw std::runtime_error("usage: grid_abn PLAN.json OUTPUT.bin THREADS [--wicks|--windows]");
        const std::string_view count(argv[3]);
        unsigned workers = 0;
        const auto [end, error] = std::from_chars(count.data(), count.data() + count.size(), workers);
        if (error != std::errc{} || end != count.data() + count.size())
            throw std::runtime_error("invalid worker count");
        if (std::filesystem::file_size(argv[1]) > (128U << 20))
            throw std::runtime_error("oversized ABN plan");
        std::ifstream input(argv[1]);
        const auto plan = nlohmann::json::parse(input);
        std::cout << grid::sweep::selection::prepare_abn(plan, argv[2], workers, wicks, windows).dump() << '\n';
        return 0;
    } catch (const std::exception& error) {
        std::cerr << "ABN preparation failed: " << error.what() << '\n';
        return 1;
    }
}
