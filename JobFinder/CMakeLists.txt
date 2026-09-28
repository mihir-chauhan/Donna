cmake_minimum_required(VERSION 3.16)
project(jobfinder CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Release)
endif()

find_package(CURL REQUIRED)
find_package(SQLite3 REQUIRED)
find_package(Threads REQUIRED)

add_executable(jobfinder
  src/main.cpp
  src/app.cpp
  src/db.cpp
  src/job.cpp
  src/json.cpp
  src/html.cpp
  src/http_client.cpp
  src/http_server.cpp
  src/sources.cpp
  src/util.cpp
)

target_include_directories(jobfinder PRIVATE src)
# CMake 4 renamed the imported SQLite target; the old name still works but warns.
if(TARGET SQLite3::SQLite3)
  set(JOBFINDER_SQLITE SQLite3::SQLite3)
else()
  set(JOBFINDER_SQLITE SQLite::SQLite3)
endif()
target_link_libraries(jobfinder PRIVATE CURL::libcurl ${JOBFINDER_SQLITE} Threads::Threads)
target_compile_options(jobfinder PRIVATE -Wall -Wextra -Wno-unused-parameter)

# Keep the web assets next to the binary so it can find them when run from anywhere.
add_custom_command(TARGET jobfinder POST_BUILD
  COMMAND ${CMAKE_COMMAND} -E copy_directory
          ${CMAKE_SOURCE_DIR}/web $<TARGET_FILE_DIR:jobfinder>/web)
