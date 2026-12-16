cmake_minimum_required(VERSION 3.20)
project(grid_futures_research LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
find_package(OpenSSL 3 REQUIRED COMPONENTS Crypto)

set(RESEARCH_SOURCE ${CMAKE_CURRENT_SOURCE_DIR}/../backtest)
add_executable(grid_futures_research
    main.cpp
    ${RESEARCH_SOURCE}/numeric.cpp
    ${RESEARCH_SOURCE}/history.cpp
    ${RESEARCH_SOURCE}/futures_dataset.cpp
    ${RESEARCH_SOURCE}/futures_engine.cpp
    ${RESEARCH_SOURCE}/futures_replay.cpp)
target_include_directories(grid_futures_research PRIVATE ${RESEARCH_SOURCE})
target_link_libraries(grid_futures_research PRIVATE OpenSSL::Crypto)
target_compile_options(grid_futures_research PRIVATE
    -Wall -Wextra -Wconversion -Wsign-conversion -Wshadow -Werror)
