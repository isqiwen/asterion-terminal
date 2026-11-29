# Standalone C++ sliding-window and state-space operators shared by Lab and Trading's
# offline Python runtime. Has no Futures, DuckDB, Parquet or network dependencies.
if(NOT ASTERION_PYTHON_HOME)
  return()
endif()
set(Python_EXECUTABLE "${ASTERION_PYTHON_HOME}/bin/python3.12")
set(PYBIND11_FINDPYTHON ON)
find_package(Python 3.12 EXACT REQUIRED COMPONENTS Interpreter Development.Module)
find_package(pybind11 CONFIG REQUIRED)
pybind11_add_module(asterion_operators operators.cpp operators_module.cpp)
set_source_files_properties(operators.cpp PROPERTIES COMPILE_OPTIONS -ffp-contract=off)
set_target_properties(asterion_operators PROPERTIES LIBRARY_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/strategy-python")
asterion_target_defaults(asterion_operators)
