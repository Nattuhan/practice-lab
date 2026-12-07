import {
  AlertTriangle,
  Bluetooth,
  AudioWaveform,
  ChevronUp,
  CloudUpload,
  Download,
  FileAudio,
  FolderPlus,
  Gauge,
  HardDrive,
  History,
  ListEnd,
  Maximize,
  Music,
  Music2,
  PanelLeft,
  Pause,
  Play,
  Plus,
  RefreshCw,
  Repeat2,
  RotateCcw,
  Settings2,
  SkipBack,
  Square,
  Trash2,
  Timer,
  TrendingUp,
  Upload,
  Volume2,
  VolumeX,
  X,
  Youtube,
  createIcons,
} from "lucide";
import WaveSurfer from "wavesurfer.js";
import RegionsPlugin from "wavesurfer.js/dist/plugins/regions.esm.js";

const icons = {
  AlertTriangle, Bluetooth, AudioWaveform, ChevronUp, CloudUpload, Download, FileAudio, FolderPlus, Gauge, ListEnd,
  HardDrive, History, Maximize, Music, Music2, PanelLeft, Pause, Play, Plus, RefreshCw, Repeat2,
  RotateCcw, Settings2, SkipBack, Square, Timer, Trash2, TrendingUp, Upload, Volume2, VolumeX, X, Youtube,
};

const renderIcons = () => createIcons({ icons });

export { RegionsPlugin, WaveSurfer, renderIcons };
