cmake_minimum_required(VERSION 3.16)
project(ArbEngine VERSION 0.3.8 LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
option(ARBENGINE_SANITIZERS "Enable address and undefined-behavior sanitizers" OFF)

if(CMAKE_CXX_COMPILER_ID MATCHES "GNU|Clang")
  add_compile_options(-Wall -Wextra)
  if(ARBENGINE_SANITIZERS)
    add_compile_options(-fsanitize=address,undefined -fno-omit-frame-pointer)
    add_link_options(-fsanitize=address,undefined)
  endif()
elseif(ARBENGINE_SANITIZERS)
  message(FATAL_ERROR "ARBENGINE_SANITIZERS requires GCC or Clang")
endif()

find_package(PkgConfig REQUIRED)
pkg_check_modules(ARBCURL REQUIRED IMPORTED_TARGET libcurl>=7.85)
pkg_check_modules(ARBCRYPTO REQUIRED IMPORTED_TARGET libcrypto>=1.1)
pkg_check_modules(ARBJSON REQUIRED IMPORTED_TARGET jsoncpp>=1.9.4)

add_library(arbcore STATIC src/amount.cpp)
target_include_directories(arbcore PUBLIC ${CMAKE_CURRENT_SOURCE_DIR}/src)
target_link_libraries(arbcore PUBLIC PkgConfig::ARBCRYPTO)

add_executable(arbengine
  src/main.cpp
  src/rpc.cpp
  src/shadow_capture.cpp
  src/shadow_runtime.cpp
  src/shadow_execution.cpp
  src/shadow_stress.cpp
  src/survival.cpp
  src/ws_heads.cpp
)
target_link_libraries(arbengine PRIVATE arbcore PkgConfig::ARBCURL PkgConfig::ARBJSON)

include(CTest)
if(BUILD_TESTING)
  find_package(Python3 REQUIRED COMPONENTS Interpreter)
  add_executable(arb_tests tests/test.cpp)
  target_link_libraries(arb_tests PRIVATE arbcore)
  add_test(NAME arb_tests COMMAND arb_tests)
  add_executable(shadow_execution_tests tests/test_shadow_execution.cpp src/shadow_execution.cpp)
  target_link_libraries(shadow_execution_tests PRIVATE arbcore)
  add_test(NAME shadow_execution_tests COMMAND shadow_execution_tests)
  add_executable(quant_tests tests/test_quant.cpp)
  target_link_libraries(quant_tests PRIVATE arbcore)
  add_test(NAME quant_tests COMMAND quant_tests)
  add_test(
    NAME quote_reference
    COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/tests/test_quote_reference.py $<TARGET_FILE:arb_tests>
  )
  add_test(
    NAME shadow_rpc_integration
    COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/tests/test_live.py $<TARGET_FILE:arbengine>
  )
  add_test(
    NAME shadow_recovery
    COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/tests/test_recovery.py $<TARGET_FILE:arbengine>
  )
  add_test(NAME evolution_replay COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/tests/test_evolution.py)
  add_test(NAME quant_comparison
    COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/tests/test_compare_policies.py
  )
  add_test(NAME survival_archive
    COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/tests/test_survival.py $<TARGET_FILE:arbengine>
  )
  add_test(NAME quant_workbench
    COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/tests/test_workbench.py $<TARGET_FILE:arbengine>
  )
  add_test(NAME stress_batch
    COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/tests/test_stress_batch.py $<TARGET_FILE:arbengine>
  )
  add_test(NAME strategy_batch
    COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/tests/test_strategy_batch.py $<TARGET_FILE:arbengine>
  )
  add_test(NAME evolution_loop
    COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/tests/test_evolution_loop.py $<TARGET_FILE:arbengine>
  )
  add_test(NAME shadow_evolution
    COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/tests/test_shadow_evolution.py $<TARGET_FILE:arbengine>
  )
  add_test(NAME shadow_evolution_worker
    COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/tests/test_shadow_evolution_worker.py
  )
  set_tests_properties(quote_reference shadow_rpc_integration shadow_recovery evolution_replay quant_comparison survival_archive quant_workbench stress_batch strategy_batch evolution_loop shadow_evolution shadow_evolution_worker PROPERTIES
    WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR}
    TIMEOUT 90
  )
endif()
