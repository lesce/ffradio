# frozen_string_literal: true

require "curses"
require "open3"
require "debug"
require "json"

include Curses

# Get streams from files (option => stream link)
radios_file = (File.read('radios.json'))
radios = JSON.parse(radios_file).merge({ "Exit" => nil })


# Initialize the screen
init_screen
start_color
curs_set(0) # Hide the cursor
noecho # Disable echoing of typed characters

# Menu options
options = radios.keys
longes_word = options.sort_by { it.size }.last.size
index = 0

def print_logo()
  # ASCII logo
  l1 = "     _   _           _   _"
  l2 = "    /   /             \\   \\ "
  l3 = "   (   (  (` (-o-) `)  )   )"
  l4 = "    \\   \\_ `  -+-  ` _/   /"
  l5 = "     \\_       -+-       _/"
  l6 = "              -+-"
  l7 = "            FFRADIO"
  setpos(1,1)
  addstr(l1)
  setpos(2,1)
  addstr(l2)
  setpos(3,1)
  addstr(l3)
  setpos(4,1)
  addstr(l4)
  setpos(5,1)
  addstr(l5)
  setpos(6,1)
  addstr(l6)
  setpos(8,1)
  addstr(l7)
  refresh
end

# Create a window
win = Window.new(options.size + 2, longes_word + 8, 9, 1) # height, width, start_y, start_x
win.box # Draw a box around the window

loop do
  previous_handler = Signal.trap("INT") {}

  win.clear
  print_logo
  win.box
  init_pair(1, COLOR_BLACK, COLOR_YELLOW)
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
        print_logo()
        init_pair(2, COLOR_BLACK, COLOR_YELLOW)
        attrs = color_pair(2)
        attron(attrs)
        setpos(9, 1)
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
