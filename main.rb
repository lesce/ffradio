# frozen_string_literal: true

require "curses"
require "open3"
require "debug"
require "json"

include Curses

radios_file = (File.read('radios.json'))
radios = JSON.parse(radios_file).merge({ "Exit" => nil })


# Initialize the screen
init_screen
start_color
curs_set(0) # Hide the cursor
noecho # Disable echoing of typed characters

# Create a window
win = Window.new(8, 25, 1, 1) # height, width, start_y, start_x
win.box # Draw a box around the window

# Menu options
options = radios.keys
index = 0

loop do
  previous_handler = Signal.trap("INT") {}

  win.clear
  win.box
  init_pair(1, COLOR_WHITE, COLOR_RED)
  attrs = color_pair(1)
  options.each_with_index do |option, i|
    win.setpos(i+1,2)
    if i == index
      win.attron(attrs)
      win.addstr(option) # Highlight selected option
      win.attroff(attrs)
    else
      win.addstr(option)
    end
  end

  win.refresh

  win.keypad(true)
  key = win.getch
  case key
  when KEY_UP
    index = (index - 1) % options.size
  when KEY_DOWN
    index = (index + 1) % options.size
  when 10 # Enter key
    break if options[index] == "Exit"
    begin
      Open3.popen3("ffplay -i #{radios[options[index]]} -autoexit -hide_banner -nodisp") do |stdin, stdout, stderr, wait_thread|
        clear
        refresh
        setpos(1, cols/2)
        addstr("CTRL + C to stop")
        stdin.close
        init_pair(2, COLOR_YELLOW, COLOR_BLUE)
        attrs = color_pair(2)
        attron(attrs)
        setpos(2, cols/2)
        stderr.each_line do |line|
          addstr(line)
          refresh
          win.refresh
        end
        attroff(attrs)
      end
    ensure
      Signal.trap("INT", previous_handler)
      clear
      refresh
    end
  end
end

# Clean up
close_screen

