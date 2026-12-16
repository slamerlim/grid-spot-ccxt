#include "futures_replay.hpp"

#include <exception>
#include <iostream>

int main(int argc, char** argv) {
    if (argc != 2 && argc != 3) {
        std::cerr << "Usage: grid_futures_research DATASET.json [DISCOVERY_PLAN.json]\n";
        return 2;
    }
    try {
        if (argc == 2) grid::futures::replay(argv[1], std::cout);
        else grid::futures::replay(argv[1], argv[2], std::cout);
        return 0;
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 2;
    }
}
