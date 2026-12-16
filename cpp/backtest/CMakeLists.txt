cmake_minimum_required(VERSION 3.20)
project(grid_backtest VERSION 0.1 LANGUAGES CXX)

option(GRID_SANITIZE "Enable address and undefined behavior sanitizers" OFF)
option(GRID_LTO "Enable checked release interprocedural optimization (no fast math)" OFF)
if(GRID_LTO)
  if(GRID_SANITIZE)
    message(FATAL_ERROR "Use separate LTO release and sanitizer builds")
  endif()
  include(CheckIPOSupported)
  check_ipo_supported(RESULT GRID_IPO_AVAILABLE OUTPUT GRID_IPO_ERROR LANGUAGES CXX)
  if(NOT GRID_IPO_AVAILABLE)
    message(FATAL_ERROR "Requested LTO is unavailable: ${GRID_IPO_ERROR}")
  endif()
  set(CMAKE_INTERPROCEDURAL_OPTIMIZATION TRUE)
endif()
set(GRID_PYTHON "" CACHE FILEPATH "Optional supported Python interpreter for exact reference parity")
set(GRID_COMPARISON_REFERENCE "" CACHE FILEPATH "Optional frozen audited binary COPY outside module1_n for compatibility tests")
set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
find_package(OpenSSL 3 REQUIRED COMPONENTS Crypto)
find_package(Threads REQUIRED)

add_library(grid_joint_peaks SHARED EXCLUDE_FROM_ALL portfolio_joint_peaks.cpp)
set_target_properties(grid_joint_peaks PROPERTIES PREFIX "" OUTPUT_NAME "joint-peaks")
target_compile_options(grid_joint_peaks PRIVATE -Wall -Wextra -Wconversion -Werror)

add_library(grid_research numeric.cpp history.cpp market.cpp engine.cpp simulator.cpp portfolio.cpp study.cpp trace.cpp comparison.cpp sweep.cpp sweep_units.cpp sweep_selection_features.cpp)
target_sources(grid_research PRIVATE futures_dataset.cpp futures_engine.cpp futures_replay.cpp)
target_include_directories(grid_research PUBLIC ${CMAKE_CURRENT_SOURCE_DIR})
target_include_directories(grid_research SYSTEM PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}/vendor)
target_link_libraries(grid_research PUBLIC OpenSSL::Crypto Threads::Threads)
target_compile_options(grid_research PUBLIC -Wall -Wextra -Wconversion -Wsign-conversion -Wshadow -Werror)
if(GRID_SANITIZE)
  target_compile_options(grid_research PUBLIC -fsanitize=address,undefined -fno-omit-frame-pointer)
  target_link_options(grid_research PUBLIC -fsanitize=address,undefined)
endif()

add_executable(grid_backtest main.cpp)
target_link_libraries(grid_backtest PRIVATE grid_research)
enable_testing()
add_executable(grid_futures_engine_tests futures_engine_tests.cpp)
target_link_libraries(grid_futures_engine_tests PRIVATE grid_research)
add_test(NAME grid_futures_engine COMMAND grid_futures_engine_tests)
add_executable(grid_backtest_tests tests.cpp)
target_link_libraries(grid_backtest_tests PRIVATE grid_research)
add_test(NAME grid_backtest_primitives COMMAND grid_backtest_tests)
add_executable(grid_portfolio_tests portfolio_tests.cpp)
target_link_libraries(grid_portfolio_tests PRIVATE grid_research)
add_test(NAME grid_backtest_portfolio COMMAND grid_portfolio_tests)
add_executable(grid_engine_tests engine_tests.cpp)
target_link_libraries(grid_engine_tests PRIVATE grid_research)
add_test(NAME grid_backtest_engine COMMAND grid_engine_tests)
add_executable(grid_floor_grid_tests floor_grid_tests.cpp)
target_link_libraries(grid_floor_grid_tests PRIVATE grid_research)
add_test(NAME grid_backtest_floor_grid COMMAND grid_floor_grid_tests)
add_executable(grid_sweep_tests sweep_tests.cpp)
target_link_libraries(grid_sweep_tests PRIVATE grid_research)
add_test(NAME grid_backtest_research_sweep COMMAND grid_sweep_tests)
add_executable(grid_sweep_units_tests sweep_units_tests.cpp)
target_link_libraries(grid_sweep_units_tests PRIVATE grid_research)
add_test(NAME grid_backtest_sweep_units COMMAND grid_sweep_units_tests)
if(GRID_PYTHON)
  add_test(NAME grid_backtest_floor_integration
    COMMAND ${GRID_PYTHON} ${CMAKE_CURRENT_SOURCE_DIR}/floor_grid_tests.py $<TARGET_FILE:grid_backtest>)
  set_tests_properties(grid_backtest_floor_integration PROPERTIES TIMEOUT 120)
  add_test(NAME grid_backtest_comparison
    COMMAND ${GRID_PYTHON} ${CMAKE_CURRENT_SOURCE_DIR}/comparison_tests.py $<TARGET_FILE:grid_backtest> ${GRID_COMPARISON_REFERENCE})
  set_tests_properties(grid_backtest_comparison PROPERTIES TIMEOUT 120)
  add_test(NAME grid_backtest_study_integration
    COMMAND ${GRID_PYTHON} ${CMAKE_CURRENT_SOURCE_DIR}/study_tests.py $<TARGET_FILE:grid_backtest>)
  set_tests_properties(grid_backtest_study_integration PROPERTIES TIMEOUT 120)
  add_test(NAME grid_backtest_python_math_parity
    COMMAND ${GRID_PYTHON} -m grid.research.module1_reference --cpp $<TARGET_FILE:grid_backtest>)
  set_tests_properties(grid_backtest_python_math_parity PROPERTIES
    ENVIRONMENT "PYTHONPATH=${CMAKE_CURRENT_SOURCE_DIR}/../../src"
    TIMEOUT 120)
  add_test(NAME grid_backtest_python_lifecycle_parity
    COMMAND ${GRID_PYTHON} -m grid.research.module1_lifecycle --cpp $<TARGET_FILE:grid_backtest>)
  set_tests_properties(grid_backtest_python_lifecycle_parity PROPERTIES
    ENVIRONMENT "PYTHONPATH=${CMAKE_CURRENT_SOURCE_DIR}/../../src"
    TIMEOUT 120)
  add_test(NAME grid_backtest_python_bar_parity
    COMMAND ${GRID_PYTHON} -m grid.research.module1_bars --cpp $<TARGET_FILE:grid_backtest>)
  set_tests_properties(grid_backtest_python_bar_parity PROPERTIES
    ENVIRONMENT "PYTHONPATH=${CMAKE_CURRENT_SOURCE_DIR}/../../src"
    TIMEOUT 120)
  add_test(NAME grid_backtest_python_portfolio_nav_parity
    COMMAND ${GRID_PYTHON} -m grid.research.module1_portfolio --cpp $<TARGET_FILE:grid_portfolio_tests>)
  set_tests_properties(grid_backtest_python_portfolio_nav_parity PROPERTIES
    ENVIRONMENT "PYTHONPATH=${CMAKE_CURRENT_SOURCE_DIR}/../../src"
    TIMEOUT 120)
endif()
